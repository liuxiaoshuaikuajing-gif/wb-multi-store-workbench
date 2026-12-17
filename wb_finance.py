"""Daily seller account balance snapshots and day-over-day comparison."""

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
import threading
import time

import shared

BJ = timezone(timedelta(hours=8))
MIN_REFRESH_GAP = 70  # WB /api/v1/account/balance allows 1 req / 60s per store
AUTO_REFRESH_GAP = 1800  # Periodic background refresh every 30 minutes
_BACKOFF_LOCK = threading.Lock()
_STORE_BACKOFF = {}
_TICK_LOCK = threading.Lock()
_LAST_TICK_RUN = 0.0

SCHEMA = """
CREATE TABLE IF NOT EXISTS balance_snapshots (
  store_id TEXT NOT NULL,
  snap_date TEXT NOT NULL,
  currency TEXT NOT NULL DEFAULT 'CNY',
  current_amount REAL NOT NULL,
  for_withdraw REAL NOT NULL DEFAULT 0,
  first_current REAL NOT NULL,
  updated_at INTEGER NOT NULL,
  PRIMARY KEY (store_id, snap_date)
);
CREATE INDEX IF NOT EXISTS balance_snapshots_date_idx ON balance_snapshots(snap_date, store_id);
"""


@contextmanager
def _db(write=False):
    with closing(shared.db()) as conn:
        if write:
            with conn:
                conn.executescript(SCHEMA)
                yield conn
        else:
            yield conn


def init_db():
    with _db(write=True):
        pass


def has_finance_scope(store):
    if not store or store.get("sandbox"):
        return False
    return bool(int(store.get("scopes") or 0) & (1 << shared.CATEGORIES["finance"]))


def parse_balance_amount(raw):
    """Parse WB balance numeric field.

    On finance-api.wildberries.cn, CNY balances (current / for_withdraw) are returned as
    integer minor units (fen, 1/100 yuan), whereas decimal float values already represent major units.
    """
    if raw is None or isinstance(raw, bool):
        return 0.0
    if isinstance(raw, int):
        return round(raw / 100.0, 2)
    if isinstance(raw, float):
        return round(raw, 2)
    text = str(raw).strip()
    if not text:
        return 0.0
    if "." in text:
        return round(float(text), 2)
    return round(int(text) / 100.0, 2)


def fetch_store_balance(store):
    """Call WB GET /api/v1/account/balance for one formal store."""
    if not has_finance_scope(store):
        raise ValueError("该店铺令牌未开通「财务」读取权限或为测试沙盒。")
    data = shared.wb(store, "finance", "/api/v1/account/balance")
    if not isinstance(data, dict):
        raise shared.WBError("WB 财务接口返回格式异常。")
    cur_raw = data.get("current") if "current" in data else data.get("balance")
    wd_raw = data.get("for_withdraw") if "for_withdraw" in data else data.get("forWithdraw")
    return {
        "currency": str(data.get("currency") or "CNY").strip() or "CNY",
        "current": parse_balance_amount(cur_raw),
        "forWithdraw": parse_balance_amount(wd_raw),
    }


def _record_snapshot(store, snap_date, bal, now=None):
    ts = int(now if now is not None else time.time())
    with _db(write=True) as conn:
        if "connection_version" in store:
            active = conn.execute(
                "SELECT 1 FROM stores WHERE id=? AND removed_at IS NULL AND connection_version=?",
                (store["id"], store["connection_version"]),
            ).fetchone()
            if not active:
                return False
        conn.execute(
            """INSERT INTO balance_snapshots
               (store_id, snap_date, currency, current_amount, for_withdraw, first_current, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(store_id, snap_date) DO UPDATE SET
                 currency=excluded.currency,
                 current_amount=excluded.current_amount,
                 for_withdraw=excluded.for_withdraw,
                 updated_at=excluded.updated_at""",
            (
                store["id"],
                snap_date,
                bal["currency"],
                float(bal["current"]),
                float(bal["forWithdraw"]),
                float(bal["current"]),
                ts,
            ),
        )
    return True


def _scoped_stores(store_ids=None, allowed_ids=None):
    with _db() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                """SELECT id, name, sandbox, scopes, store_group
                   FROM stores
                   WHERE removed_at IS NULL AND sandbox=0
                   ORDER BY store_group, name COLLATE NOCASE"""
            )
        ]
    if store_ids:
        picked = {str(x).strip() for x in store_ids if str(x).strip()}
        rows = [r for r in rows if r["id"] in picked]
    elif allowed_ids is not None:
        allow = {str(x).strip() for x in allowed_ids}
        rows = [r for r in rows if r["id"] in allow]
    return rows


def refresh_balances(store_ids=None, *, allowed_ids=None, force=False, max_workers=6):
    """Refresh real-time balances for eligible formal stores while respecting WB's 60s/store limit."""
    init_db()
    target_meta = _scoped_stores(store_ids, allowed_ids)
    now = int(time.time())
    today_str = datetime.now(BJ).date().isoformat()
    min_gap = MIN_REFRESH_GAP if force else AUTO_REFRESH_GAP

    with _db() as conn:
        recent_rows = {
            r["store_id"]: int(r["updated_at"])
            for r in conn.execute(
                "SELECT store_id, updated_at FROM balance_snapshots WHERE snap_date=?",
                (today_str,),
            )
        }

    to_fetch = []
    skipped_cooldown = 0
    skipped_scope = 0
    for meta in target_meta:
        if not has_finance_scope(meta):
            skipped_scope += 1
            continue
        last_ts = recent_rows.get(meta["id"], 0)
        with _BACKOFF_LOCK:
            backoff_until = _STORE_BACKOFF.get(meta["id"], 0)
        if now - last_ts < min_gap or now < backoff_until:
            skipped_cooldown += 1
            continue
        to_fetch.append(meta["id"])

    updated = 0
    errors = []

    def _run_one(sid):
        store = shared.store(sid)
        bal = fetch_store_balance(store)
        snap_day = datetime.now(BJ).date().isoformat()
        _record_snapshot(store, snap_day, bal)
        return sid, store["name"], bal

    if to_fetch:
        workers = max(1, min(int(max_workers or 6), len(to_fetch)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(_run_one, sid): sid for sid in to_fetch}
            for fut in as_completed(futs):
                sid = futs[fut]
                try:
                    fut.result()
                    updated += 1
                except shared.WBError as exc:
                    if exc.status == 429:
                        wait_sec = max(MIN_REFRESH_GAP, int(exc.retry_after or 60) + 5)
                        with _BACKOFF_LOCK:
                            _STORE_BACKOFF[sid] = int(time.time()) + wait_sec
                    errors.append({"storeId": sid, "message": str(exc)})
                except Exception as exc:
                    errors.append({"storeId": sid, "message": shared.short_error(exc)})

    return {
        "totalStores": len(target_meta),
        "attempted": len(to_fetch),
        "updated": updated,
        "skippedCooldown": skipped_cooldown,
        "skippedScope": skipped_scope,
        "errors": errors,
    }


def summary(store_ids=None, *, allowed_ids=None, today_date=None):
    """Return cached balance total and yesterday delta for scoped formal stores."""
    target_meta = _scoped_stores(store_ids, allowed_ids)
    today_d = today_date or datetime.now(BJ).date()
    today_str = today_d.isoformat()
    yest_str = (today_d - timedelta(days=1)).isoformat()

    today_map = {}
    yest_map = {}
    last_known_map = {}

    with _db() as conn:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='balance_snapshots'"
        ).fetchone()
        if exists:
            for r in conn.execute(
                """SELECT store_id, snap_date, currency, current_amount, for_withdraw, first_current, updated_at
                   FROM balance_snapshots
                   WHERE snap_date IN (?, ?)""",
                (today_str, yest_str),
            ):
                row = dict(r)
                if row["snap_date"] == today_str:
                    today_map[row["store_id"]] = row
                else:
                    yest_map[row["store_id"]] = row

            missing_today = [m["id"] for m in target_meta if m["id"] not in today_map]
            if missing_today:
                ph = ",".join("?" for _ in missing_today)
                for r in conn.execute(
                    f"""SELECT b.store_id, b.snap_date, b.currency, b.current_amount, b.for_withdraw, b.updated_at
                        FROM balance_snapshots b
                        JOIN (
                            SELECT store_id, MAX(snap_date) max_date
                            FROM balance_snapshots
                            WHERE snap_date <= ? AND store_id IN ({ph})
                            GROUP BY store_id
                        ) m ON b.store_id = m.store_id AND b.snap_date = m.max_date""",
                    [today_str] + missing_today,
                ):
                    last_known_map[r["store_id"]] = dict(r)

    items = []
    total_current = 0.0
    total_withdraw = 0.0
    comparable_today = 0.0
    comparable_yest = 0.0
    covered_stores = 0
    today_stores = 0
    compared_stores = 0
    last_updated = None
    needs_sync = False

    for meta in target_meta:
        sid = meta["id"]
        has_scope = has_finance_scope(meta)
        t_row = today_map.get(sid)
        y_row = yest_map.get(sid)
        latest = t_row or last_known_map.get(sid)

        cur = round(float(latest["current_amount"]), 2) if latest else None
        wd = round(float(latest["for_withdraw"]), 2) if latest else None
        yest = round(float(y_row["current_amount"]), 2) if y_row else None
        has_today = t_row is not None
        has_yest = y_row is not None
        delta = round(float(t_row["current_amount"]) - float(y_row["current_amount"]), 2) if (t_row and y_row) else None
        upd = int(latest["updated_at"]) if latest else None
        currency = (latest or {}).get("currency") or "CNY"

        if cur is not None:
            covered_stores += 1
            total_current += cur
            total_withdraw += wd or 0.0
        if has_today:
            today_stores += 1
        elif has_scope:
            needs_sync = True
        if delta is not None:
            compared_stores += 1
            comparable_today += float(t_row["current_amount"])
            comparable_yest += float(y_row["current_amount"])
        if upd is not None and (last_updated is None or upd > last_updated):
            last_updated = upd

        items.append(
            {
                "storeId": sid,
                "storeName": meta["name"],
                "storeGroup": meta.get("store_group") or "new",
                "currency": currency,
                "current": cur,
                "forWithdraw": wd,
                "yesterday": yest,
                "delta": delta,
                "hasToday": has_today,
                "hasYesterday": has_yest,
                "hasScope": has_scope,
                "snapDate": (latest or {}).get("snap_date") or "",
                "updatedAt": upd,
            }
        )

    items.sort(key=lambda x: (1 if x["current"] is None else 0, -(x["current"] or 0.0), x["storeName"].lower()))

    return {
        "currency": "CNY",
        "todayDate": today_str,
        "yesterdayDate": yest_str,
        "totalStores": len(target_meta),
        "coveredStores": covered_stores,
        "todayStores": today_stores,
        "comparedStores": compared_stores,
        "totalCurrent": round(total_current, 2),
        "totalForWithdraw": round(total_withdraw, 2),
        "yesterdayTotal": round(comparable_yest, 2) if compared_stores else None,
        "comparableCurrent": round(comparable_today, 2) if compared_stores else None,
        "delta": round(comparable_today - comparable_yest, 2) if compared_stores else None,
        "lastUpdated": last_updated,
        "needsSync": needs_sync,
        "stores": items,
    }


def tick():
    """Periodic non-blocking daily snapshot refresh called from workflow.tick_loop."""
    global _LAST_TICK_RUN
    now = time.time()
    with _TICK_LOCK:
        if now - _LAST_TICK_RUN < 300:
            return
        _LAST_TICK_RUN = now

    def _run():
        try:
            refresh_balances(force=False)
        except Exception as exc:
            shared.event("同步店铺余额", shared.short_error(exc), level="error")

    threading.Thread(target=_run, daemon=True, name="balance-tick").start()
