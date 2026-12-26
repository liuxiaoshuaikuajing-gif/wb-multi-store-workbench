"""Store-scoped online catalog snapshots, independently dated WB readings and sync state."""

from contextlib import closing
import json
from math import ceil
import time

import shared


RETENTION = 60 * 86400
SYNC_INTERVAL = 6 * 3600
FRESH = 300


def init():
    with closing(shared.db()) as db, db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS catalog_sync (
                store_id TEXT PRIMARY KEY REFERENCES stores(id) ON DELETE CASCADE,
                visited INTEGER NOT NULL, cards_at INTEGER DEFAULT 0, synced_at INTEGER DEFAULT 0,
                phase TEXT NOT NULL DEFAULT 'cards', after_nm INTEGER DEFAULT 0, due INTEGER DEFAULT 0,
                retry_at INTEGER DEFAULT 0, strikes INTEGER DEFAULT 0, detail TEXT DEFAULT '', revision INTEGER DEFAULT 1,
                pending_due INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS catalog_cards (
                store_id TEXT NOT NULL, nm INTEGER NOT NULL, trash INTEGER NOT NULL, search TEXT NOT NULL,
                payload TEXT NOT NULL, observed INTEGER NOT NULL, PRIMARY KEY(store_id,nm)
            );
            CREATE INDEX IF NOT EXISTS catalog_card_scope ON catalog_cards(store_id,trash,nm);
            CREATE TABLE IF NOT EXISTS catalog_readings (
                store_id TEXT NOT NULL, kind TEXT NOT NULL, item INTEGER NOT NULL,
                payload TEXT NOT NULL, observed INTEGER NOT NULL, PRIMARY KEY(store_id,kind,item)
            );
            CREATE INDEX IF NOT EXISTS catalog_reading_age ON catalog_readings(observed);
            CREATE INDEX IF NOT EXISTS catalog_card_age ON catalog_cards(observed);
            CREATE TABLE IF NOT EXISTS catalog_card_scan (
                store_id TEXT PRIMARY KEY, revision INTEGER NOT NULL, started INTEGER NOT NULL,
                trash INTEGER NOT NULL, cursor TEXT NOT NULL, pages INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS catalog_staged_cards (
                store_id TEXT NOT NULL, nm INTEGER NOT NULL, trash INTEGER NOT NULL, search TEXT NOT NULL,
                payload TEXT NOT NULL, observed INTEGER NOT NULL, PRIMARY KEY(store_id,nm)
            );
            CREATE TRIGGER IF NOT EXISTS catalog_reset_incomplete_scan
            AFTER UPDATE OF connection_version,owner_agent_id ON stores
            WHEN OLD.connection_version<>NEW.connection_version OR OLD.owner_agent_id IS NOT NEW.owner_agent_id
            BEGIN
                DELETE FROM catalog_card_scan WHERE store_id=NEW.id;
                DELETE FROM catalog_staged_cards WHERE store_id=NEW.id;
                UPDATE catalog_sync SET revision=revision+1,phase='cards',due=0,after_nm=0 WHERE store_id=NEW.id;
                DELETE FROM catalog_cards WHERE store_id=NEW.id AND OLD.owner_agent_id IS NOT NEW.owner_agent_id;
                DELETE FROM catalog_readings WHERE store_id=NEW.id AND OLD.owner_agent_id IS NOT NEW.owner_agent_id;
            END;
        """)


def touch(sid):
    now = int(time.time())
    with closing(shared.db()) as db, db:
        db.execute("""INSERT INTO catalog_sync(store_id,visited) VALUES(?,?)
            ON CONFLICT(store_id) DO UPDATE SET visited=excluded.visited WHERE visited < ?""", (sid, now, now - 60))


def status(sid):
    with closing(shared.db()) as db:
        row = db.execute("""SELECT c.*,coalesce(s.pages,0) AS cardPages FROM catalog_sync c
            LEFT JOIN catalog_card_scan s ON s.store_id=c.store_id AND s.revision=c.revision
            WHERE c.store_id=?""", (sid,)).fetchone()
    return dict(row) if row else {}


def queue(sid, restart=False):
    touch(sid)
    with closing(shared.db()) as db, db:
        db.execute("""UPDATE catalog_sync SET phase='cards',after_nm=0,due=0,detail='',revision=revision+1
                      WHERE store_id=? AND (phase='idle' OR ?)""", (sid, restart))
    return status(sid)


def limited(sid, seconds):
    now = ceil(time.time())
    with closing(shared.db()) as db, db:
        db.execute("INSERT OR IGNORE INTO catalog_sync(store_id,visited) VALUES(?,?)", (sid, now))
        db.execute("""UPDATE catalog_sync SET
            retry_at=MAX(retry_at, ? + CASE WHEN ?>0 THEN ? ELSE MIN(300,5*(1 << MIN(strikes,6))) END),
            strikes=MIN(strikes+1,7) WHERE store_id=?""", (now, seconds, seconds, sid))


def price_success(sid):
    with closing(shared.db()) as db, db:
        db.execute("UPDATE catalog_sync SET retry_at=0,strikes=0 WHERE store_id=? AND strikes>0", (sid,))


def get(sid, kind, ids):
    ids = list(dict.fromkeys(ids))
    out = {}
    with closing(shared.db()) as db:
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            marks = ','.join('?' for _ in part)
            rows = db.execute(f"""SELECT item,payload,observed FROM catalog_readings
                WHERE store_id=? AND kind=? AND observed>? AND item IN ({marks})""",
                (sid, kind, int(time.time()) - RETENTION, *part))
            out.update((r[0], (json.loads(r[1]), r[2])) for r in rows)
    return out


def put(sid, kind, values, observed):
    if not values:
        return
    with closing(shared.db()) as db, db:
        if kind.startswith("stock:"):
            put_stock(db,sid,kind,values,observed)
            return
        db.executemany("""INSERT INTO catalog_readings VALUES(?,?,?,?,?)
            ON CONFLICT(store_id,kind,item) DO UPDATE SET payload=excluded.payload,observed=excluded.observed
            WHERE excluded.observed>=catalog_readings.observed""",
            ((sid, kind, k, json.dumps(v, ensure_ascii=False), observed) for k, v in values.items()))
        if kind == 'price':
            db.executemany("""DELETE FROM catalog_readings WHERE store_id=? AND kind='retryPrice'
                              AND item=? AND observed<=?""", ((sid, nm, observed) for nm in values))


def put_stock(db, sid, kind, amounts, observed):
    """Store the latest response separately from the last explicit quantity for missing-row checks."""
    known = "known-"+kind
    upsert = """INSERT INTO catalog_readings VALUES(?,?,?,?,?)
        ON CONFLICT(store_id,kind,item) DO UPDATE SET payload=excluded.payload,observed=excluded.observed
        WHERE excluded.observed>=catalog_readings.observed"""
    # Promote a legacy numeric cache entry before replacing its current reading with an omission.
    missing = [cid for cid,qty in amounts.items() if qty is None]
    for start in range(0,len(missing),500):
        group = missing[start:start+500]
        placeholders = ",".join("?" for _ in group)
        db.execute("""INSERT INTO catalog_readings
            SELECT store_id,?,item,payload,observed FROM catalog_readings WHERE store_id=? AND kind=?
              AND payload!='null' AND item IN (""" + placeholders + """)
            ON CONFLICT(store_id,kind,item) DO UPDATE SET payload=excluded.payload,observed=excluded.observed
            WHERE excluded.observed>=catalog_readings.observed""",(known,sid,kind,*group))
    db.executemany(upsert,((sid,known,cid,str(qty),observed) for cid,qty in amounts.items() if qty is not None))
    db.executemany(upsert,((sid,kind,cid,"null" if qty is None else str(qty),observed) for cid,qty in amounts.items()))
    zeros = [cid for cid,qty in amounts.items() if qty==0]
    for start in range(0,len(zeros),500):
        group = zeros[start:start+500]
        db.execute("""DELETE FROM catalog_readings WHERE store_id=? AND kind=? AND observed<=?
                   AND item IN (""" + ",".join("?" for _ in group) + ")",(sid,"pending-zero-"+kind,observed,*group))


def protected_stock_rows(sid, wid, ids):
    kind = "stock:"+str(wid)
    known = get(sid,"known-"+kind,ids)
    for cid,(amount,stamp) in get(sid,kind,ids).items():
        if amount is not None and (cid not in known or stamp>=known[cid][1]):
            known[cid] = amount,stamp
    return ({cid for cid,(amount,_) in known.items() if amount is not None and amount>0}
            | set(get(sid,"pending-zero-"+kind,ids)))


def card_rows(sid, cards, trash, observed):
    for card in cards:
        nm = int(card['nmID'])
        compact = {key: card.get(key) for key in ('nmID', 'vendorCode', 'title', 'sizes')}
        compact['photos'] = (card.get('photos') or [])[:1]
        search = f"{nm} {card.get('vendorCode') or ''} {card.get('title') or ''}".casefold()
        yield sid, nm, int(trash), search, json.dumps(compact, ensure_ascii=False), observed


def remember(sid, cards, trash, observed):
    with closing(shared.db()) as db, db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute('SELECT 1 FROM catalog_sync WHERE store_id=? AND cards_at>=?', (sid, observed)).fetchone():
            return
        db.executemany("""INSERT INTO catalog_cards VALUES(?,?,?,?,?,?)
            ON CONFLICT(store_id,nm) DO UPDATE SET trash=excluded.trash,search=excluded.search,
            payload=excluded.payload,observed=excluded.observed WHERE excluded.observed>=catalog_cards.observed""",
            card_rows(sid, cards, trash, observed))


def page(sid, trash, search, limit, offset):
    where = ['store_id=?', 'trash=?', 'observed>?']
    args = [sid, int(trash), int(time.time()) - RETENTION]
    for word in search.casefold().split():
        where.append('instr(search,?)>0')
        args.append(word)
    predicate = ' AND '.join(where)
    with closing(shared.db()) as db, db:
        db.execute('BEGIN')
        total = db.execute('SELECT count(*) FROM catalog_cards WHERE ' + predicate, args).fetchone()[0]
        rows = db.execute('SELECT payload FROM catalog_cards WHERE ' + predicate + ' ORDER BY nm DESC LIMIT ? OFFSET ?',
                          (*args, limit, offset))
        cards = [json.loads(r[0]) for r in rows]
    return cards, {'offset': offset + limit} if offset + limit < total else None, total


def cleanup():
    cutoff = int(time.time()) - RETENTION
    with closing(shared.db()) as db, db:
        db.execute('DELETE FROM catalog_cards WHERE observed<=?', (cutoff,))
        db.execute('DELETE FROM catalog_readings WHERE observed<=?', (cutoff,))
        db.execute('DELETE FROM catalog_sync WHERE visited<=?', (cutoff,))
        db.execute('DELETE FROM catalog_card_scan WHERE started<=?', (cutoff,))
        db.execute('DELETE FROM catalog_staged_cards WHERE store_id NOT IN (SELECT store_id FROM catalog_card_scan)')
        db.execute('DELETE FROM product_images WHERE updated<=?', (cutoff,))
