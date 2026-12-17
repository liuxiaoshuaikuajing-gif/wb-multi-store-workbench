"""Stable chronological ordering of locally identified Feishu procurement rows."""

from contextlib import closing
from datetime import datetime, timedelta
import json
import math
import secrets
import time
from urllib.parse import quote, urlencode

import orders_feishu as fs
import orders_sync as orders
import shared


READ_ROWS = 1000
MAX_SPAN = 2000
MAX_MOVES = 12
SORT_SECONDS = 35


def order_time(value):
    """Normalize a WB timestamp or a Feishu date cell to Beijing time at sheet precision."""
    value = fs._cell(value)
    try:
        if type(value) in (int, float) and math.isfinite(value):
            return datetime(1899, 12, 30) + timedelta(seconds=round(value * 86400))
        if not isinstance(value, str):
            return None
        stamp = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if stamp.tzinfo:
            stamp = stamp.astimezone(orders.BJ).replace(tzinfo=None)
        return stamp.replace(microsecond=0)
    except (OverflowError, ValueError):
        return None


def _known(sheet, remote, duplicates, agent_id, group):
    """Match absolute row identities in the active owner/group; ambiguous display keys remain fixed."""
    by_id = "store_id" in sheet.mapping
    order_ids = sorted(
        {key[1] for key in remote if key not in duplicates and key[1].isascii() and key[1].isdigit()}
    )
    known = {}
    with closing(shared.db()) as db:
        for i in range(0, len(order_ids), 400):
            chunk = order_ids[i : i + 400]
            marks = ",".join("(?)" for _ in chunk)
            # An order number can occur under the same display name in another tenant.
            # Determine uniqueness before the scope filter; never return other tenants' order data.
            aliases = (
                ""
                if by_id
                else """
                JOIN (SELECT store_name,order_id FROM wb_orders WHERE order_id IN (SELECT id FROM requested)
                      GROUP BY store_name,order_id HAVING COUNT(*)=1) u
                  ON u.store_name=o.store_name AND u.order_id=o.order_id"""
            )
            fields = db.execute(
                """WITH requested(id) AS (VALUES """
                + marks
                + """)
                SELECT o.store_id,o.store_name,o.order_id,o.created_at,o.nm_id,o.article,s.connection_version
                FROM wb_orders o JOIN stores s ON s.id=o.store_id"""
                + aliases
                + """
                WHERE s.owner_agent_id IS ? AND s.store_group=? AND s.sandbox=0 AND s.removed_at IS NULL
                  AND o.order_id IN (SELECT id FROM requested)""",
                (*chunk, agent_id, group),
            )
            for item in fields:
                key = (item["store_id"] if by_id else item["store_name"], item["order_id"])
                if key not in remote or key in duplicates:
                    continue
                physical, cells = remote[key]
                stamp = order_time(item["created_at"])
                if physical < 2 or stamp is None or order_time(cells.get("created_at")) != stamp:
                    continue
                if sheet.month and stamp.strftime("%Y-%m") != sheet.month:
                    continue
                if any(
                    str(fs._cell(cells.get(k)) or "").strip() not in ("", str(item[k] or "").strip())
                    for k in ("article", "nm_id")
                ):
                    continue
                known[key] = (stamp, item["store_id"], item["connection_version"])
    return known


def _read_keys(sheet, first, count):
    fields = ("store_id" if "store_id" in sheet.mapping else "store_name", "order_id")
    columns = [fs.col(sheet.mapping[f]) for f in fields]
    keys = []
    revision = None
    for start in range(first, first + count, READ_ROWS):
        end = min(start + READ_ROWS - 1, first + count - 1)
        ranges = ["{}!{}{}:{}{}".format(sheet.id, col, start, col, end) for col in columns]
        query = urlencode({"ranges": ",".join(ranges), "valueRenderOption": "UnformattedValue"})
        reply = sheet.api.request(sheet.base + "/values_batch_get?" + query)
        current = reply["data"].get("revision")
        if revision is not None and current != revision:
            raise fs.FeishuError("飞书版本在分批读取订单键时发生变化，下轮将重新核验。")
        revision = current
        parts = reply["data"]["valueRanges"]
        by_range = {part.get("range"): part.get("values", []) for part in parts}
        if len(parts) != 2 or set(by_range) != set(ranges):
            raise fs.FeishuError("飞书未返回完整的店铺及订单编号范围，暂缓排序。")
        values = [by_range[r] for r in ranges]
        for offset in range(end - start + 1):
            keys.append(
                tuple(
                    str(fs._cell(col[offset][0]) or "").strip() if offset < len(col) and col[offset] else ""
                    for col in values
                )
            )
    return keys


def _check_scope(known, keys, agent_id, group):
    stores = {(known[k][1], known[k][2]) for k in keys}
    with closing(shared.db()) as db:
        active = set(
            map(
                tuple,
                db.execute(
                    """SELECT id,connection_version FROM stores WHERE owner_agent_id IS ?
            AND store_group=? AND sandbox=0 AND removed_at IS NULL""",
                    (agent_id, group),
                ),
            )
        )
    if not stores <= active:
        raise fs.FeishuError("相关店铺的接入、归属或分组发生变化，正在等待重新核验订单。")


def _pending(scope):
    with closing(shared.db()) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS feishu_sort_moves(
            scope TEXT PRIMARY KEY,owner TEXT NOT NULL,nonce TEXT NOT NULL,first_row INTEGER NOT NULL,
            split_at INTEGER NOT NULL,before_keys TEXT NOT NULL)""")
        return db.execute("SELECT * FROM feishu_sort_moves WHERE scope=?", (scope,)).fetchone()


def _clear(scope, nonce):
    with closing(shared.db()) as db, db:
        db.execute("DELETE FROM feishu_sort_moves WHERE scope=? AND nonce=?", (scope, nonce))


def _confirmed(sheet, scope, nonce, first, before, split):
    actual = _read_keys(sheet, first, len(before))
    after = before[split:] + before[:split]
    if actual == after:
        _clear(scope, nonce)
        return after
    last = first + len(before) - 1
    if actual == before:
        raise fs.FeishuError(
            "飞书第 {} 至 {} 行的移动回执待核对，当前仍为移动前顺序，下轮将继续回读。".format(first, last)
        )
    raise fs.FeishuError(
        "飞书第 {} 至 {} 行在移动期间发生其他调整，已保留记录，等待核对整段订单。".format(first, last)
    )


def _move(sheet, scope, owner, first, before, split, known, agent_id, group):
    with fs.WRITE_LOCK:
        if _read_keys(sheet, first, len(before)) != before:
            raise fs.FeishuError(
                "飞书第 {} 至 {} 行与排序前的订单不一致，下次同步将重新定位。".format(
                    first, first + len(before) - 1
                )
            )
        _check_scope(known, before, agent_id, group)
        nonce = secrets.token_hex(16)
        with closing(shared.db()) as db, db:
            saved = db.execute(
                "INSERT OR IGNORE INTO feishu_sort_moves VALUES(?,?,?,?,?,?)",
                (
                    scope,
                    owner,
                    nonce,
                    first,
                    split,
                    json.dumps(before, ensure_ascii=False, separators=(",", ":")),
                ),
            )
            if not saved.rowcount:
                raise fs.FeishuError("本表已有一项移动待核对，下轮将先回读原记录。")
        path = "/open-apis/sheets/v3/spreadsheets/{}/sheets/{}/move_dimension".format(
            quote(sheet.doc, safe=""), quote(sheet.id, safe="")
        )
        body = {
            "source": {
                "major_dimension": "ROWS",
                "start_index": first + split - 1,
                "end_index": first + len(before) - 2,
            },
            "destination_index": first - 1,
        }
        try:
            sheet.api.request(path, "POST", body)
        except (fs.FeishuError, OSError) as exc:
            status = getattr(exc, "http_status", 0)
            rejected = (
                (400 <= status < 500 and status != 408)
                or getattr(exc, "business", False)
                or getattr(exc, "not_dispatched", False)
                or getattr(exc, "definitely_unsent", False)
            )
            if rejected:
                _clear(scope, nonce)
                raise
        return _confirmed(sheet, scope, nonce, first, before, split)


def _scope(sheet, agent_id, group):
    if (sheet.agent_id, sheet.group) != (agent_id, group) or group not in ("old", "new"):
        raise fs.FeishuError("采购表与本次同步的账户或店铺分组不一致。")
    return json.dumps([sheet.doc, sheet.id], separators=(",", ":")), json.dumps(
        [agent_id, group], separators=(",", ":")
    )


def _positions(remote):
    positions = {key: row for key, (row, _) in remote.items()}
    if len(set(positions.values())) != len(positions):
        raise fs.FeishuError("同一物理行对应多个订单，等待重新读取采购表。")
    return positions


def _settle(sheet, scope, owner, remote, duplicates):
    with fs.WRITE_LOCK:
        pending = _pending(scope)
        if not pending:
            return None
        if pending["owner"] != owner:
            raise fs.FeishuError("该工作表已有另一账户或分组的移动待核对。")
        first, split = pending["first_row"], pending["split_at"]
        before = [tuple(key) for key in json.loads(pending["before_keys"])]
        positions = _positions(remote)
        if any(key not in positions or key in duplicates for key in before):
            raise fs.FeishuError("未能完整定位上次移动的订单，等待重新读取采购表。")
        at_rows = {row: key for key, row in positions.items()}
        initial = [at_rows.get(row) for row in range(first, first + len(before))]
        if initial not in (before, before[split:] + before[:split]):
            raise fs.FeishuError("上次移动的行范围已变化，等待重新核验订单。")
        after = _confirmed(sheet, scope, pending["nonce"], first, before, split)
        return first, after, len(before) - split


def settle_before_write(sheet, remote, duplicates, *, agent_id, group):
    """Check the last positional write. True requires refreshing the full row snapshot."""
    scope, owner = _scope(sheet, agent_id, group)
    return _settle(sheet, scope, owner, remote, duplicates) is not None


def sort_orders(sheet, remote, duplicates, *, agent_id, group):
    deadline = time.monotonic() + SORT_SECONDS
    scope, owner = _scope(sheet, agent_id, group)
    positions = _positions(remote)
    moved = operations = 0
    settled = _settle(sheet, scope, owner, remote, duplicates)
    if settled:
        first, after, moved = settled
        positions.update((key, first + i) for i, key in enumerate(after))
        operations = 1
    known = _known(sheet, remote, duplicates, agent_id, group)
    ordered = sorted(known, key=positions.__getitem__)
    blocks = []
    start = 0
    while start < len(ordered):
        end = start + 1
        while end < len(ordered) and positions[ordered[end]] == positions[ordered[end - 1]] + 1:
            end += 1
        blocks.append(ordered[start:end])
        start = end
    blocked = 0
    latest = None
    for block in blocks:
        times = [known[k][0] for k in block]
        if latest is not None and min(times) < latest:
            blocked += 1
        latest = max(max(times), latest) if latest is not None else max(times)
    for current in blocks:
        wanted = sorted(current, key=lambda k: known[k][0])
        top = positions[current[0]]
        i = 0
        while i < len(current):
            if current[i] == wanted[i]:
                i += 1
                continue
            if operations and (operations >= MAX_MOVES or time.monotonic() >= deadline):
                return {
                    "moved": moved,
                    "operations": operations,
                    "remaining": True,
                    "blocked": blocked,
                    "positions": positions,
                }
            source = current.index(wanted[i], i + 1)
            length = 1
            while (
                length < MAX_SPAN - 1
                and source + length < len(current)
                and current[source + length] == wanted[i + length]
            ):
                length += 1
            if source + length - i > MAX_SPAN:
                length = min(length, MAX_SPAN // 2)
            destination = max(i, source + length - MAX_SPAN)
            before = current[destination : source + length]
            after = _move(
                sheet, scope, owner, top + destination, before, source - destination, known, agent_id, group
            )
            current[destination : source + length] = after
            positions.update((key, top + destination + offset) for offset, key in enumerate(after))
            moved += length
            operations += 1
            if destination == i:
                i += length
    return {
        "moved": moved,
        "operations": operations,
        "remaining": False,
        "blocked": blocked,
        "positions": positions,
    }
