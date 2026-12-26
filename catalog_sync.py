"""Read WB into the online catalog cache. Only completed card enumerations replace membership."""

import json
import threading
import time

import catalog_cache as cache
import catalog_card_verify
import catalog_price_sync
import catalog_stock_verify
import image_cache
import shared
import wb_catalog
import wb_ops


_lock = threading.Lock()
_running = set()
_next_cleanup = 0


def _sync_cards(store, revision):
    sid = store["id"]
    now = int(time.time())
    with wb_ops._connection() as db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("""SELECT 1 FROM catalog_sync c JOIN stores s ON s.id=c.store_id
                WHERE c.store_id=? AND c.revision=? AND s.connection_version=? AND s.removed_at IS NULL""",
                (sid,revision,store["connection_version"])).fetchone():
            return
        scan = db.execute("""SELECT trash,cursor,started FROM catalog_card_scan WHERE store_id=?
            AND revision=? AND started>?""", (sid, revision, now-cache.RETENTION)).fetchone()
        if scan is None:
            started = time.time()
            db.execute("DELETE FROM catalog_staged_cards WHERE store_id=?", (sid,))
            db.execute("INSERT OR REPLACE INTO catalog_card_scan VALUES(?,?,?,0,'',0)", (sid, revision, started))
        else:
            started = scan["started"]
    trash = bool(scan and scan["trash"])
    cursor = json.loads(scan["cursor"]) if scan and scan["cursor"] else None
    seen = set()
    while True:
        _retry_due_prices(store)
        cards, nxt = wb_ops._page(store, "", 100, cursor, trash=trash)
        marker = json.dumps(nxt, sort_keys=True) if nxt else ""
        if nxt and (nxt == cursor or (trash, marker) in seen):
            with wb_ops._connection() as db:
                db.execute("DELETE FROM catalog_card_scan WHERE store_id=? AND revision=?", (sid, revision))
            raise ValueError("WB 返回重复的商品游标，下次将重新读取，已发布的列表仍可浏览。")
        seen.add((trash, marker))
        with wb_ops._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("""SELECT 1 FROM catalog_sync c JOIN stores s ON s.id=c.store_id
                WHERE c.store_id=? AND c.revision=? AND s.removed_at IS NULL AND s.connection_version=?""",
                (sid, revision, store["connection_version"])).fetchone():
                return
            observed = int(time.time())
            db.executemany("INSERT OR REPLACE INTO catalog_staged_cards VALUES(?,?,?,?,?,?)",
                           cache.card_rows(sid, cards, trash, observed))
            if trash and not nxt:
                db.execute("DELETE FROM catalog_cards WHERE store_id=? AND observed<=?", (sid,started))
                # A targeted post-write read can be newer than an earlier page of this scan.
                db.execute("INSERT OR IGNORE INTO catalog_cards SELECT * FROM catalog_staged_cards WHERE store_id=?", (sid,))
                catalog_card_verify.publish_snapshot(db, store, started)
                db.execute("DELETE FROM catalog_staged_cards WHERE store_id=?", (sid,))
                db.execute("DELETE FROM catalog_card_scan WHERE store_id=?", (sid,))
                db.execute("""UPDATE catalog_sync SET cards_at=?,phase='stocks',after_nm=0,due=0,detail=''
                    WHERE store_id=?""", (observed, sid))
                return
            cursor = nxt
            if not nxt:
                trash = True
            db.execute("""UPDATE catalog_card_scan SET trash=?,cursor=?,pages=pages+1 WHERE store_id=?""",
                       (trash, marker, sid))


def _sync_details(store, state):
    sid, phase, revision = store["id"], state["phase"], state["revision"]
    price_phase = phase == "prices"
    area = "prices" if price_phase else "marketplace"
    can_read = store["sandbox"] or store["scopes"] & (1 << shared.CATEGORIES[area])
    after = state["after_nm"]
    whs = wb_catalog.warehouses(store, force=True) if can_read and not price_phase else []
    while can_read:
        _retry_due_prices(store)
        with wb_ops._connection() as db:
            rows = db.execute("""SELECT nm,payload FROM catalog_cards WHERE store_id=? AND trash=0
                AND nm>? ORDER BY nm LIMIT 1000""", (sid, after)).fetchall()
        if not rows:
            break
        if price_phase:
            wb_catalog._price_map(store, [r["nm"] for r in rows])
        else:
            ids = {int(size.get("chrtID") or size["chrtId"]) for row in rows
                   for size in json.loads(row["payload"]).get("sizes") or [] if size.get("chrtID") or size.get("chrtId")}
            for wh in whs:
                wb_catalog._stock_readings(store, wh["id"], list(ids), force=True)
        after = rows[-1]["nm"]
        with wb_ops._connection() as db:
            if not db.execute("""UPDATE catalog_sync SET after_nm=?,detail='' WHERE store_id=? AND revision=?""",
                              (after, sid, revision)).rowcount:
                return
    with wb_ops._connection() as db:
        now = int(time.time())
        if price_phase:
            db.execute("""UPDATE catalog_sync SET phase='idle',synced_at=?,due=?,after_nm=0,detail=''
                       WHERE store_id=? AND revision=?""", (now, now + cache.SYNC_INTERVAL, sid, revision))
        else:
            db.execute("""UPDATE catalog_sync SET phase='prices',due=0,after_nm=0,detail=''
                       WHERE store_id=? AND revision=?""", (sid, revision))


def _retry_prices(store):
    sid = store["id"]
    with wb_ops._connection() as db:
        rows = db.execute("""SELECT item,observed FROM catalog_readings WHERE store_id=? AND kind='retryPrice'
            AND observed>? ORDER BY observed LIMIT 1000""", (sid, int(time.time()) - cache.RETENTION)).fetchall()
    if not rows:
        return
    wb_catalog._price_map(store, [r[0] for r in rows], fresh_after=int(time.time()) - cache.FRESH)


def _retry_due_prices(store):
    sid = store["id"]
    state = cache.status(sid)
    now = int(time.time())
    if max(state["retry_at"], state["pending_due"]) <= now:
        try:
            _retry_prices(store)
        except (shared.WBError, ValueError) as exc:
            if getattr(exc, "status", 0) != 429:
                with wb_ops._connection() as db:
                    db.execute("UPDATE catalog_sync SET pending_due=? WHERE store_id=?", (now + 300, sid))


def run(sid):
    store = shared.store(sid)
    _retry_due_prices(store)
    state = cache.status(sid)
    now = int(time.time())
    if state["due"] > now:
        return
    if state["phase"] == "idle":
        with wb_ops._connection() as db:
            db.execute("""UPDATE catalog_sync SET phase='cards',after_nm=0,due=0,detail='',revision=revision+1
                          WHERE phase='idle' AND store_id=?""", (sid,))
        state = cache.status(sid)
    revision = state["revision"]
    while state["phase"] != "idle" and state["revision"] == revision:
        if state["phase"] == "cards":
            _sync_cards(store, revision)
        elif state["phase"] == "prices" and state["retry_at"] > int(time.time()):
            return
        else:
            _sync_details(store, state)
        state = cache.status(sid)


def _worker(sid):
    try:
        run(sid)
    except Exception as exc:
        due = int(time.time()) + 300
        if getattr(exc, "status", 0) == 429:
            due = int(time.time()) + max(1, exc.retry_after)
            state = cache.status(sid)
            if state["phase"] == "prices":
                due = max(due, state["retry_at"])
        with wb_ops._connection() as db:
            db.execute("UPDATE catalog_sync SET detail=?,due=? WHERE store_id=?", (shared.short_error(exc), due, sid))
    finally:
        with _lock:
            _running.discard(sid)


def start(sid):
    with _lock:
        if sid in _running or len(_running) >= 2:
            return
        _running.add(sid)
    threading.Thread(target=_worker, args=(sid,), daemon=True, name="catalog-sync").start()


def receipt_tick():
    catalog_price_sync.tick()
    catalog_stock_verify.tick()


def tick():
    global _next_cleanup
    receipt_tick()
    wb_catalog.work_receipt_tick()
    now = int(time.time())
    if now >= _next_cleanup:
        catalog_card_verify.cleanup()
        catalog_price_sync.cleanup()
        cache.cleanup()
        image_cache.cleanup()
        _next_cleanup = now + 3600
    with wb_ops._connection() as db:
        rows = db.execute("""SELECT c.store_id FROM catalog_sync c JOIN stores s ON s.id=c.store_id
            WHERE s.removed_at IS NULL AND s.expires>? AND c.visited>? AND (
              (c.due<=? AND (c.phase!='prices' OR c.retry_at<=?)) OR
              (max(c.retry_at,c.pending_due)<=? AND EXISTS(SELECT 1 FROM catalog_readings r
               WHERE r.store_id=c.store_id AND r.kind='retryPrice')))
            ORDER BY c.due,c.visited DESC""", (now, now-cache.RETENTION, now, now, now)).fetchall()
    for row in rows:
        start(row[0])
