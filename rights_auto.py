"""Per-store, receipt-driven processing of authenticated rights-holder complaints."""

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
import unicodedata
from datetime import datetime, timezone
from urllib.parse import urlencode

import shared
import wb_ops
import wb_pdf


_locks = [threading.Lock() for _ in range(127)]
_manual_worker = threading.Lock()
MANUAL_LEASE_SECONDS = 180
PROOF_AGE = 600
READ_STATES = {"closed", "withdrawn", "answered"}


def now():
    return int(time.time())


def init():
    with wb_ops._connection() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS rights_watch (
          store_id TEXT PRIMARY KEY, version INTEGER NOT NULL, enabled INTEGER NOT NULL,
          supplier TEXT NOT NULL DEFAULT '', seen INTEGER DEFAULT 0, last_ok INTEGER DEFAULT 0, note TEXT DEFAULT '');
        CREATE TABLE IF NOT EXISTS rights_claims (
          store_id TEXT NOT NULL, claim TEXT NOT NULL, members TEXT NOT NULL DEFAULT '[]',
          phase TEXT NOT NULL DEFAULT 'checking', detail TEXT DEFAULT '', updated INTEGER DEFAULT 0,
          retry INTEGER DEFAULT 0, attempt TEXT DEFAULT '', attachment TEXT DEFAULT '', digest TEXT DEFAULT '',
          reply TEXT DEFAULT '', pdf BLOB, supplier TEXT NOT NULL, owner INTEGER NOT NULL,
          verify_since INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(store_id,claim));
        CREATE TABLE IF NOT EXISTS rights_items (
          store_id TEXT NOT NULL, claim TEXT NOT NULL, nm INTEGER NOT NULL,
          evidence TEXT DEFAULT '', archived_intent INTEGER DEFAULT 0,
          PRIMARY KEY(store_id,claim,nm));
        """)
        columns = {row[1] for row in db.execute("PRAGMA table_info(rights_claims)")}
        if "supplier" not in columns:
            db.execute("ALTER TABLE rights_claims ADD COLUMN supplier TEXT NOT NULL DEFAULT ''")
            db.execute("""UPDATE rights_claims SET supplier=COALESCE((SELECT w.supplier FROM rights_watch w
                          WHERE w.store_id=rights_claims.store_id),'')""")
        if "owner" not in columns:
            db.execute("ALTER TABLE rights_claims ADD COLUMN owner INTEGER NOT NULL DEFAULT 0")
            db.execute("""UPDATE rights_claims SET owner=COALESCE((SELECT s.owner_agent_id FROM stores s
                          WHERE s.id=rights_claims.store_id),0)""")
        if "verify_since" not in columns:
            db.execute("ALTER TABLE rights_claims ADD COLUMN verify_since INTEGER NOT NULL DEFAULT 0")
        for name, definition in (
            ("manual_revision", "INTEGER NOT NULL DEFAULT 0"), ("manual_round", "INTEGER NOT NULL DEFAULT 0"),
            ("manual_lease", "TEXT NOT NULL DEFAULT ''"), ("manual_until", "INTEGER NOT NULL DEFAULT 0"),
            ("manual_failures", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if name not in columns:
                db.execute("ALTER TABLE rights_claims ADD COLUMN " + name + " " + definition)
        item_columns = {r[1] for r in db.execute("PRAGMA table_info(rights_items)")}
        if "manual_round" not in item_columns:
            db.execute("ALTER TABLE rights_items ADD COLUMN manual_round INTEGER NOT NULL DEFAULT 0")
        if "archive_verified" not in item_columns:
            db.execute("ALTER TABLE rights_items ADD COLUMN archive_verified INTEGER NOT NULL DEFAULT 0")
            for r in db.execute("SELECT rowid,evidence FROM rights_items WHERE archived_intent=1 AND evidence<>''").fetchall():
                if json.loads(r["evidence"]).get("state") == "archived":
                    db.execute("UPDATE rights_items SET archive_verified=1 WHERE rowid=?", (r["rowid"],))
        db.execute("CREATE INDEX IF NOT EXISTS rights_manual_due ON rights_claims(phase,retry,manual_until)")


def _keys():
    try:
        data = json.loads(os.environ.get("WB_CLAIMS_PROVIDER_KEYS", "{}"))
    except ValueError:
        return {}
    return {k:v for k,v in data.items() if isinstance(k,str) and isinstance(v,str)
            and re.fullmatch("[0-9a-f]{64}", v)} if isinstance(data,dict) else {}


def provider_store(token):
    if not isinstance(token,str) or not 32 <= len(token) <= 512:
        return None
    digest = hashlib.sha256(token.encode()).hexdigest()
    stores = [sid for sid,v in _keys().items() if hmac.compare_digest(v,digest)]
    return stores[0] if len(stores)==1 else None


def _writable(store):
    return not store["sandbox"] and not store["readonly"] and store["expires"] > now() and (store["scopes"] & 18) == 18


def configure(store, enabled):
    if type(enabled) is not bool:
        raise ValueError("启用状态无效。")
    if enabled and not _writable(store):
        raise ValueError("需要有效的正式店铺商品和 FBS 库存写权限。")
    if enabled and store["id"] not in _keys():
        raise ValueError("本店尚待接入授权投诉渠道。")
    with wb_ops._connection() as db:
        db.execute("""INSERT INTO rights_watch(store_id,version,enabled) VALUES(?,?,?)
          ON CONFLICT(store_id) DO UPDATE SET enabled=excluded.enabled,
          supplier=CASE WHEN version=excluded.version THEN supplier ELSE '' END,version=excluded.version""",
                   (store["id"],store["connection_version"],int(enabled)))
    shared.event("投诉自动处理", "已启用" if enabled else "已暂停", store["id"])
    return {"enabled":enabled}


def watches(stores):
    keys = _keys()
    with wb_ops._connection() as db:
        rows = {r["store_id"]:r for r in db.execute("SELECT * FROM rights_watch")}
    out = []
    for s in stores:
        sid = s["id"]
        w = rows.get(sid)
        current = w and w["version"] == s["connection_version"]
        out.append({"id":sid,"name":s["name"],"sellerSid":sid[3:],"supplierId":w["supplier"] if current else "",
                    "enabled":bool(current and w["enabled"]), "providerConfigured":sid in keys,
                    "lastCheck":w["seen"] if current else 0, "lastSuccess":w["last_ok"] if current else 0,
                    "detail":w["note"] if current else "", "canWithdraw":_writable(s),"readonly":bool(s["readonly"])})
    return out


def heartbeat(store, b):
    ok = b.get("ok") is True
    with wb_ops._connection() as db:
        db.execute("""UPDATE rights_watch SET seen=?,last_ok=CASE WHEN ? THEN ? ELSE last_ok END,note=?
          WHERE store_id=? AND version=? AND enabled=1""",(now(),ok,now(),str(b.get("detail",""))[:500],store["id"],store["connection_version"]))
    return {"ok":True}


def _identity(store,b):
    sid = store["id"]
    supplier = str(b.get("supplierId",""))
    if (not _writable(store) or b.get("store") != sid or b.get("sellerSid") != sid[3:]
            or not re.fullmatch(r"[1-9][0-9]{0,17}",supplier)):
        raise PermissionError("投诉来源店铺身份或写权限不符。")
    with wb_ops._connection() as db:
        row = db.execute("""SELECT w.supplier FROM rights_watch w JOIN stores s ON s.id=w.store_id
          WHERE w.store_id=? AND w.enabled=1 AND w.version=s.connection_version AND w.version=?
          AND s.removed_at IS NULL""",(sid,store["connection_version"])).fetchone()
    if not row or (row[0] and row[0]!=supplier):
        raise PermissionError("本店未启用或 WB 商家编号不匹配。")
    return supplier


def _claim_id(value):
    value = str(value)
    if not re.fullmatch(r"[1-9][0-9]{0,19}",value):
        raise ValueError("无有效 WB 投诉编号。")
    return value


def _load(db,key):
    return db.execute("SELECT * FROM rights_claims WHERE store_id=? AND claim=?",key).fetchone()


def _owns_claim(row,store,supplier=None):
    return (row is not None and row["owner"]==(store.get("owner_agent_id") or 0)
            and (supplier is None or row["supplier"]==supplier))


def _result(row, action="wait"):
    out = {"phase":row["phase"],"detail":row["detail"],"action":action,"retryAt":row["retry"]}
    if row["attempt"]:
        out.update(attemptId=row["attempt"],text=row["reply"],pdfSha256=row["digest"],attachmentId=row["attachment"],
                   pdfName="WB-complaint-"+row["claim"]+"-verification.pdf",pdfUrl="/api/arbitration/proof?"+urlencode({
                       "store":row["store_id"],"claimId":row["claim"],"attemptId":row["attempt"]}))
    return out


def _state(db,key,phase,detail,retry=0):
    db.execute("UPDATE rights_claims SET phase=?,detail=?,updated=?,retry=? WHERE store_id=? AND claim=?",
               (phase,detail,now(),retry,*key))
    return _load(db,key)


def dispose(store,case,nm,check):
    import catalog_queue
    key = (store["id"],case,nm)
    with wb_ops._withdraw_lock(store["id"], nm):
        check()
        catalog_queue.stop_pending(store,[nm])
        card = wb_ops._by_id(store,nm)
        in_trash = card is None
        if in_trash:
            card = wb_ops._by_id(store,nm,trash=True)
        if card is None:
            with wb_ops._connection() as db:
                armed = db.execute("""SELECT 1 FROM rights_items WHERE store_id=? AND nm=?
                    AND archived_intent=1 AND (claim=? OR archive_verified=0) LIMIT 1""", (store["id"],nm,case)).fetchone()
            if armed:
                raise ValueError("已请求归档，暂未在回收站回读到商品，将继续核验。")
            return {"nm":nm,"state":"absent","at":now()}
        sizes = wb_ops._sizes(card)
        catalog_queue.stop_pending(store,sizes=sizes)
        warehouses = wb_ops._warehouses(store)
        stock_updates = []
        for wid in warehouses:
            check()
            for off in range(0,len(sizes),1000):
                group = sizes[off:off+1000]
                stocks = wb_ops._stock(store,wid,group)
                if any(i not in stocks for i in group):
                    raise ValueError("FBS 库存回读缺少规格，暂缓处置。")
                changes = [{"chrtId":i,"amount":0} for i in group if stocks[i]!=0]
                if changes:
                    stock_updates.append((wid, changes))
        for wid, changes in stock_updates:
            check()
            wb_ops._ok(wb_ops.wb(store,"marketplace","/api/v3/stocks/"+str(wid),"PUT",{"stocks":changes}))
        if not in_trash:
            wb_ops._verify_all_zero(store, warehouses, sizes, wb_ops._by_id(store,nm))
            check()
            with wb_ops._connection() as db:
                if not db.execute("""UPDATE rights_items SET archived_intent=1 WHERE store_id=? AND claim=?
                      AND nm=? AND archived_intent=0 AND NOT EXISTS(
                          SELECT 1 FROM rights_items pending WHERE pending.store_id=? AND pending.nm=?
                          AND pending.archived_intent=1 AND pending.archive_verified=0)""",(*key,key[0],nm)).rowcount:
                    raise ValueError("此前已请求移入回收站，等待 WB 回读。")
            try:
                wb_ops._ok(wb_ops.wb(store,"content","/content/v2/cards/delete/trash","POST",{"nmIDs":[nm]},retry_rate=False))
            except shared.WBError as exc:
                if exc.status in (400,401,403,429) or exc.business:
                    with wb_ops._connection() as db:
                        db.execute("UPDATE rights_items SET archived_intent=0 WHERE store_id=? AND claim=? AND nm=?",key)
                raise
        trashed = wb_ops._by_id(store,nm,trash=True)
        if not trashed:
            raise ValueError("移入回收站尚待回读核实。")
        wb_ops._verify_all_zero(store,warehouses,sizes,trashed)
        with wb_ops._connection() as db:
            db.execute("UPDATE rights_items SET archive_verified=1 WHERE store_id=? AND nm=? AND archived_intent=1",
                       (store["id"],nm))
        return {"nm":nm,"state":"archived","warehouses":warehouses,"sizes":sizes,"at":now()}


def make_pdf(store,case,proofs,reply):
    lines = [reply, ""]
    for p in proofs:
        when = datetime.fromtimestamp(p["at"],timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        lines.append("WB %s · %s" % (p["nm"],when))
        if p["state"]=="absent":
            lines.append("Не найден ни в списке товаров, ни в корзине. / 在售列表和回收站均未查到。")
        else:
            lines.extend(["В корзине. Остаток 0 по каждому складу и размеру. / 已核实在回收站，各仓各规格库存为零。",
                          "Склады FBS: "+", ".join(map(str,p["warehouses"])), "Размеры: "+", ".join(map(str,p["sizes"]))])
    return wb_pdf.reply_pdf(case,", ".join(str(p["nm"]) for p in proofs),store["name"],"\n".join(lines))


def observe(store,b):
    supplier = _identity(store,b)
    c = b.get("claim") or {}
    key = (store["id"],_claim_id(c.get("id")))
    supplied = c.get("nmIds")
    valid = (c.get("complete") is True and str(c.get("supplierId"))==supplier and
             isinstance(supplied,list) and 0<len(supplied)<=1000 and
             all(type(v) is int and 0<v<2**53 for v in supplied))
    members = sorted(set(supplied)) if valid else []
    packed = json.dumps(members)
    state = c.get("state")
    allowed = valid and state=="pending" and c.get("hasSellerReply") is False
    # Persist a stop even if a concurrent worker is inside a slow WB stock read.
    with wb_ops._connection() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("INSERT OR IGNORE INTO rights_claims(store_id,claim,supplier,owner) VALUES(?,?,?,?)",
                   (*key,supplier,store.get("owner_agent_id") or 0))
        row = _load(db,key)
        if row["manual_revision"]:
            raise PermissionError("此案已通过工作台登记。")
        if not _owns_claim(row,store,supplier):
            raise PermissionError("案件与当前商家身份不符。")
        if row["phase"]=="confirmed":
            return _result(row)
        if not row["attempt"] and db.execute("""SELECT 1 FROM rights_cases WHERE store_id=? AND case_no=?
               AND coalesce(submitted_at,'')<>'' LIMIT 1""",key).fetchone():
            return _result(_state(db,key,"skipped","历史记录已登记提交，保留原记录并跳过重复处置"))
        if row["attempt"]:
            if row["phase"]=="sent_check":
                return _result(row,"verify")
            if not allowed or row["members"]!=packed or row["phase"]=="review":
                return _result(_state(db,key,"review","投诉状态或涉诉商品已变化，停止原回复"),"verify")
            if row["phase"]=="upload_check":
                return _result(row,"verify")
        if not allowed:
            phase = "skipped" if str(c.get("supplierId"))==supplier and (state in READ_STATES or c.get("hasSellerReply") is True) else "review"
            return _result(_state(db,key,phase,"已撤回、关闭或已有回复" if phase=="skipped" else "投诉归属、状态或涉诉明细待核对"))
        if not db.execute("""UPDATE rights_watch SET supplier=?,seen=?,last_ok=? WHERE store_id=? AND enabled=1 AND
               version=? AND (supplier='' OR supplier=?)""",(supplier,now(),now(),key[0],store["connection_version"],supplier)).rowcount:
            raise PermissionError("店铺绑定发生变化。")
        if row["members"]!=packed:
            db.execute("UPDATE rights_items SET evidence='' WHERE store_id=? AND claim=?",key)
            db.execute("UPDATE rights_claims SET members=?,retry=0,verify_since=? WHERE store_id=? AND claim=?",(packed,now(),*key))
        row = _load(db,key)
        if row["phase"] in ("skipped","review") and not row["attempt"]:
            _state(db,key,"checking","已重新读取投诉详情")
        if row["retry"]>now() and row["members"]==packed:
            return _result(_load(db,key))
        db.executemany("INSERT OR IGNORE INTO rights_items(store_id,claim,nm) VALUES(?,?,?)",((*key,n) for n in members))
    lock = _locks[hash(key)%len(_locks)]
    if not lock.acquire(False):
        return {"phase":"checking","action":"wait","detail":"正在处理本案"}
    try:
        def guard():
            _identity(store,b)
            with wb_ops._connection() as db:
                current = _load(db,key)
                if current["members"]!=packed or current["phase"] not in ("checking","uploaded"):
                    raise ValueError("投诉状态已变化，暂停原任务。")
        guard()
        with wb_ops._connection() as db:
            proofs = {r[0]:json.loads(r[1]) for r in db.execute(
                "SELECT nm,evidence FROM rights_items WHERE store_id=? AND claim=? AND evidence<>''",key)}
        for nm in members:
            # Each pass has a fixed cutoff so a long multi-product case can finish.
            if nm not in proofs or proofs[nm]["at"]<row["verify_since"]:
                p = dispose(store,key[1],nm,guard)
                guard()
                with wb_ops._connection() as db:
                    if row["attempt"] and nm in proofs and {k:v for k,v in p.items() if k!="at"}!={k:v for k,v in proofs[nm].items() if k!="at"}:
                        return _result(_state(db,key,"review","已上传的证据与本次核验不同，原回复已冻结"),"verify")
                    db.execute("UPDATE rights_items SET evidence=? WHERE store_id=? AND claim=? AND nm=?",(json.dumps(p),*key,nm))
                proofs[nm]=p
                if any(n not in proofs or proofs[n]["at"]<row["verify_since"] for n in members):
                    return {"phase":"checking","action":"wait","detail":"已核实商品 "+str(nm)}
        proof_list = [proofs[n] for n in members]
        reply = "По обращению № %s проверены товары продавца. Результаты проверки каждого артикула приведены в приложенном отчёте." % key[1]
        pdf = None if row["attempt"] else make_pdf(store,key[1],proof_list,reply)
        guard()
        with wb_ops._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = _load(db,key)
            watch = db.execute("""SELECT 1 FROM rights_watch w JOIN stores s ON s.id=w.store_id
                WHERE w.store_id=? AND w.version=s.connection_version AND w.version=? AND w.enabled=1
                AND w.supplier=? AND s.removed_at IS NULL""",(key[0],store["connection_version"],supplier)).fetchone()
            if not watch:
                return _result(row)
            if row["members"]!=packed or row["phase"] not in ("checking","uploaded"):
                return _result(row)
            if row["phase"]=="uploaded":
                return _result(_state(db,key,"sent_check","已派发回复，等待平台回读"),"send")
            db.execute("""UPDATE rights_claims SET attempt=?,reply=?,pdf=?,digest=? WHERE store_id=? AND claim=?""",
                       (secrets.token_hex(16),reply,pdf,hashlib.sha256(pdf).hexdigest(),*key))
            return _result(_state(db,key,"upload_check","已派发本案 PDF，等待原上传回执"),"upload")
    except Exception as exc:
        with wb_ops._connection() as db:
            row = _load(db,key)
            if row["members"]==packed and row["phase"] in ("checking","uploaded"):
                row = _state(db,key,row["phase"],shared.short_error(exc),now()+max(60,getattr(exc,"retry_after",0)))
            return _result(row)
    finally:
        lock.release()


def receipt(store,b):
    supplier = _identity(store,b)
    key = (store["id"],_claim_id(b.get("claimId")))
    with wb_ops._connection() as db:
        db.execute("BEGIN IMMEDIATE")
        row = _load(db,key)
        if not _owns_claim(row,store,supplier) or row["manual_revision"] or not row["attempt"] or b.get("attemptId")!=row["attempt"]:
            raise ValueError("回执与原处置任务不符。")
        event = b.get("event")
        if event=="uncertain":
            db.execute("UPDATE rights_claims SET detail=?,updated=? WHERE store_id=? AND claim=? AND phase<>'confirmed'",
                       ("等待核对原回执："+str(b.get("detail",""))[:240],now(),*key))
            return _result(_load(db,key))
        attachment = b.get("attachmentId")
        if not isinstance(attachment,str) or not 0<len(attachment.strip())<=500 or b.get("pdfSha256")!=row["digest"]:
            raise ValueError("附件回执或 PDF 摘要不匹配。")
        if event=="uploaded" and row["phase"]=="upload_check":
            db.execute("UPDATE rights_claims SET attachment=?,verify_since=? WHERE store_id=? AND claim=?",(attachment,now()-PROOF_AGE,*key))
            return _result(_state(db,key,"uploaded","WB 已返回本案附件编号"))
        if attachment!=row["attachment"]:
            raise ValueError("附件编号不匹配。")
        if event=="uploaded" and row["phase"] in ("uploaded","sent_check","confirmed"):
            return _result(row)
        if event=="confirmed" and row["phase"] in ("sent_check","confirmed") and b.get("replyText")==row["reply"]:
            return _result(_state(db,key,"confirmed","已回读本案卖家回复及对应附件"))
        raise ValueError("回执状态或回复正文不匹配。")


def proof(store,claim,attempt,*,provider=False):
    with wb_ops._connection() as db:
        claim = _claim_id(claim) if provider or type(claim) is int else _manual_case_id(claim)
        row = _load(db,(store["id"],claim))
        if (not _owns_active_claim(db,row,store) or (provider and row["manual_revision"])
                or not row["attempt"] or row["attempt"]!=attempt or not row["pdf"]):
            raise ValueError("未找到该次投诉核验 PDF。")
        return row["pdf"]


def _manual_case_id(value):
    if not isinstance(value, str) or any(unicodedata.category(ch).startswith("C") for ch in value):
        raise ValueError("案件编号含无效字符。")
    return wb_ops._string(value, "案件编号", 140)


def _owns_active_claim(db, row, store):
    if not _owns_claim(row,store):
        return False
    return bool(db.execute("""SELECT 1 FROM stores WHERE id=? AND removed_at IS NULL
        AND COALESCE(owner_agent_id,0)=?""",(store["id"],row["owner"])).fetchone())


def _manual_members(nm_ids):
    if not isinstance(nm_ids, list) or not nm_ids:
        raise ValueError("每案请登记 1 至 100 个不同的 WB 商品编号。")
    numbers = {wb_ops._number(nm, "WB 商品编号") for nm in nm_ids}
    if len(numbers) > 100:
        raise ValueError("每案至多登记 100 个不同的商品编号。")
    if max(numbers) >= 2**53:
        raise ValueError("WB 商品编号超出有效范围。")
    return sorted(numbers)


def _manual_result(db, row):
    key = (row["store_id"], row["claim"])
    records = {r["nm"]:_product_evidence(r["nm"],r["evidence"],r["manual_round"],row["manual_round"]) for r in db.execute(
        "SELECT nm,evidence,manual_round FROM rights_items WHERE store_id=? AND claim=? AND evidence<>''", key)}
    result = {
        "store":key[0], "claim":key[1], "phase":row["phase"], "detail":row["detail"],
        "retryAt":row["retry"], "updated":row["updated"],
        "products":[records.get(nm, {"nm":nm,"state":"pending"}) for nm in json.loads(row["members"])],
    }
    if row["phase"] == "manual_pdf" and row["attempt"]:
        result.update(attempt=row["attempt"], attemptId=row["attempt"],
                      pdfUrl="/api/arbitration/proof?" + urlencode(
                          {"store":key[0], "claimId":key[1], "attemptId":row["attempt"]}))
    return result


def _product_evidence(nm, raw, verified_round, current_round):
    evidence = json.loads(raw)
    if current_round and verified_round != current_round:
        return {"nm":nm, "state":"pending", "previousEvidence":evidence}
    return evidence


class _ManualStopped(ValueError):
    """This registration no longer authorizes work under the current store connection."""


class _ManualLeaseLost(Exception):
    pass


def _manual_store_guard(db, sid, owner, revision):
    store = db.execute("""SELECT id,readonly,sandbox,expires,scopes,connection_version,owner_agent_id
        FROM stores WHERE id=? AND removed_at IS NULL""", (sid,)).fetchone()
    if not store or (store["owner_agent_id"] or 0) != owner or store["connection_version"] != revision:
        raise _ManualStopped("登记时的店铺归属或接入凭据已变更，处置已暂停。")
    if not _writable(store):
        raise _ManualStopped("处置需要有效的正式店铺商品及 FBS 库存写权限。")


def _manual_history_guard(db, key, members):
    previous = db.execute("SELECT nm_id,submitted_at FROM rights_cases WHERE store_id=? AND case_no=?",key).fetchall()
    if any(r["submitted_at"] for r in previous):
        raise _ManualStopped("此案已有提交记录，无法再次进行处置。")
    if previous and {r["nm_id"] for r in previous} != set(members):
        raise _ManualStopped("同一案件的历史商品范围与本次登记不一致。")


def enqueue_manual(store, case_no, nm_ids):
    key = (store["id"], _manual_case_id(case_no))
    members = _manual_members(nm_ids)
    packed = json.dumps(members)
    owner = store.get("owner_agent_id") or 0
    revision = store["connection_version"]
    with wb_ops._connection() as db:
        db.execute("BEGIN IMMEDIATE")
        row = _load(db,key)
        if row:
            if not _owns_active_claim(db,row,store) or not row["manual_revision"]:
                raise ValueError("此案已关联其他处置记录。")
            if row["members"] != packed:
                raise ValueError("该案件已按另一组商品登记，请核对案件和商品编号。")
            if row["phase"] == "manual_pdf":
                return _manual_result(db,row)
        _manual_store_guard(db,key[0],owner,revision)
        _manual_history_guard(db,key,members)
        if row:
            if row["phase"] == "manual_processing" and revision == row["manual_revision"]:
                return _manual_result(db,row)
            if row["phase"] not in ("manual_processing","manual_review"):
                raise ValueError("案件当前状态不允许重新核验。")
            # An explicit submission can bind renewed credentials for the same seller and owner.
            # Keep prior evidence and all armed archive intents. Each item gets a fresh read.
            db.execute("""UPDATE rights_claims SET manual_revision=?,manual_round=manual_round+1,
                manual_lease='',manual_until=0,manual_failures=0 WHERE store_id=? AND claim=?""",
                       (revision,*key))
        else:
            db.execute("""INSERT INTO rights_claims(store_id,claim,supplier,owner,members,manual_revision,manual_round)
                VALUES(?,?,'',?,?,?,1)""", (*key,owner,packed,revision))
            db.executemany("INSERT INTO rights_items(store_id,claim,nm) VALUES(?,?,?)", ((*key,nm) for nm in members))
            db.execute("""UPDATE rights_items SET archived_intent=1 WHERE store_id=? AND claim=? AND nm IN (
                SELECT nm_id FROM rights_cases WHERE store_id=? AND case_no=?
                AND status IN ('zero_verified','trash_unverified','trash_stock_unverified'))""", (*key,*key))
        row = _state(db,key,"manual_processing","已登记，服务器将逐个核验本店商品。")
        return _manual_result(db,row)


def get_manual(store, claim):
    with wb_ops._connection() as db:
        row = _load(db, (store["id"],_manual_case_id(claim)))
        if not _owns_active_claim(db,row,store) or not row["manual_revision"]:
            raise ValueError("本店没有该登记案件。")
        return _manual_result(db,row)


def _manual_guard(db, key, token, members):
    db.execute("BEGIN IMMEDIATE")
    row = db.execute("""SELECT owner,manual_revision FROM rights_claims WHERE store_id=? AND claim=?
        AND phase='manual_processing' AND manual_lease=?""", (*key,token)).fetchone()
    if not row:
        raise _ManualLeaseLost()
    _manual_store_guard(db,key[0],row["owner"],row["manual_revision"])
    _manual_history_guard(db,key,members)
    db.execute("UPDATE rights_claims SET manual_until=? WHERE store_id=? AND claim=?", (now()+MANUAL_LEASE_SECONDS,*key))


def _manual_release(db,key):
    db.execute("UPDATE rights_claims SET manual_lease='',manual_until=0,manual_failures=0 WHERE store_id=? AND claim=?", key)


def run_manual_one():
    with wb_ops._connection() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("""SELECT store_id,claim,members,manual_round FROM rights_claims
            WHERE phase='manual_processing' AND retry<=? AND manual_until<=?
            ORDER BY retry,updated,store_id,claim LIMIT 1""", (now(),now())).fetchone()
        if not row:
            return False
        key = (row["store_id"],row["claim"])
        token = secrets.token_hex(16)
        db.execute("UPDATE rights_claims SET manual_lease=?,manual_until=? WHERE store_id=? AND claim=?",
                   (token,now()+MANUAL_LEASE_SECONDS,*key))
    members = json.loads(row["members"])
    generation = row["manual_round"]

    def guard():
        with wb_ops._connection() as db:
            _manual_guard(db,key,token,members)

    try:
        guard()
        store = shared.store(key[0])
        with wb_ops._connection() as db:
            proof_rows = db.execute("""SELECT nm,evidence FROM rights_items WHERE store_id=? AND claim=?
                AND manual_round=? AND evidence<>''""", (*key,generation)).fetchall()
        proofs = {p["nm"]:json.loads(p["evidence"]) for p in proof_rows}
        pending = [nm for nm in members if nm not in proofs]
        if pending:
            nm = pending[0]
            evidence = dispose(store,key[1],nm,guard)
            with wb_ops._connection() as db:
                _manual_guard(db,key,token,members)
                db.execute("""UPDATE rights_items SET evidence=?,manual_round=? WHERE store_id=? AND claim=? AND nm=?""",
                           (json.dumps(evidence),generation,*key,nm))
                message = "已核实 {} / {} 件商品。".format(len(proofs)+1,len(members))
                _state(db,key,"manual_processing",message)
                _manual_release(db,key)
            return True
        summary = "По обращению № %s проверены перечисленные товары продавца. В отчёте приведены результаты проверки." % key[1]
        pdf = make_pdf(store,key[1],[proofs[nm] for nm in members],summary)
        if not isinstance(pdf,bytes) or not pdf.startswith(b"%PDF-"):
            raise ValueError("核验凭证尚未成功生成，稍后重试。")
        with wb_ops._connection() as db:
            _manual_guard(db,key,token,members)
            db.execute("UPDATE rights_claims SET attempt=?,pdf=?,digest=? WHERE store_id=? AND claim=?",
                       (secrets.token_hex(16),pdf,hashlib.sha256(pdf).hexdigest(),*key))
            _state(db,key,"manual_pdf","所有商品已核验，PDF 凭证已生成，可下载后提交到 WB。")
            _manual_release(db,key)
    except _ManualLeaseLost:
        pass
    except Exception as exc:
        with wb_ops._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("""SELECT manual_failures FROM rights_claims WHERE store_id=? AND claim=?
                AND phase='manual_processing' AND manual_lease=?""", (*key,token)).fetchone()
            if current:
                count = current["manual_failures"]+1
                terminal = (isinstance(exc,(_ManualStopped,PermissionError))
                            or getattr(exc,"status",None) in (400,401,402,403,422) or getattr(exc,"business",False))
                delay = max(min(900,30*2**min(count-1,5)),getattr(exc,"retry_after",0))
                _state(db,key,"manual_review" if terminal else "manual_processing",shared.short_error(exc),
                       0 if terminal else now()+delay)
                db.execute("UPDATE rights_claims SET manual_lease='',manual_until=0,manual_failures=? WHERE store_id=? AND claim=?",
                           (count,*key))
    return True


def manual_tick():
    if not _manual_worker.acquire(False):
        return
    def drain():
        try:
            for _ in range(64):
                if not run_manual_one():
                    break
        except Exception as exc:
            shared.event("登记案件处置", shared.short_error(exc), level="error")
        finally:
            _manual_worker.release()
    threading.Thread(target=drain,daemon=True,name="wb-manual-claims").start()


def dashboard(stores):
    ids = [s["id"] for s in stores]
    if not ids:
        return {"stores":[],"claims":[]}
    marks = ",".join("?" for _ in ids)
    with wb_ops._connection() as db:
        claims = [dict(r) for r in db.execute("""SELECT store_id,claim,members,phase,detail,updated,retry,attempt,manual_round
          FROM rights_claims c JOIN stores s ON s.id=c.store_id AND c.owner=COALESCE(s.owner_agent_id,0)
          WHERE store_id IN ("""+marks+") ORDER BY updated DESC",ids)]
        items = {(r[0],r[1],r[2]):(r[3],r[4]) for r in db.execute(
            "SELECT store_id,claim,nm,evidence,manual_round FROM rights_items WHERE evidence<>'' AND store_id IN ("+marks+")",ids)}
    for c in claims:
        current_round = c.pop("manual_round")
        c["products"] = []
        for nm in json.loads(c.pop("members")):
            evidence = items.get((c["store_id"],c["claim"],nm))
            c["products"].append(_product_evidence(nm,*evidence,current_round) if evidence else {"nm":nm,"state":"pending"})
    return {"stores":watches(stores),"claims":claims}
