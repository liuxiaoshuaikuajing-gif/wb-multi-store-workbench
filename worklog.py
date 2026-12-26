"""Read confirmed sub-account product operations from their recorded tenant and store."""

from contextlib import closing
from datetime import date, datetime
import re

import orders_sync
import shared


KINDS = ("stock", "price", "trash")
DAY = "date(at, 'unixepoch', '+8 hours')"
CONFIRMED = "actor_role='staff' AND kind IN ('stock','price','trash')"
PENDING = {"pendingPrices": "catalog_work_price_tasks", "pendingTrash": "catalog_work_trash_pending"}


def _work_sources(columns, where):
    parts = [f"SELECT {columns} FROM catalog_work_units WHERE {CONFIRMED} AND {where}"]
    parts.extend(f"SELECT {columns} FROM {table} WHERE {where}" for table in PENDING.values())
    return " UNION ALL ".join(parts)


def _id(raw):
    if not re.fullmatch(r"[1-9][0-9]{0,18}", str(raw)) or int(raw) > 2**63 - 1:
        raise ValueError("账户编号无效。")
    return int(raw)


def _period(params):
    def parse(key):
        value = params.get(key)
        if not value:
            return None
        try:
            if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
                return date.fromisoformat(value)
        except (TypeError, ValueError):
            pass
        raise ValueError("日期格式无效，应为 YYYY-MM-DD。")

    start, end = parse("startDate"), parse("endDate")
    end = end or datetime.now(orders_sync.BJ).date()
    if start is None:
        start = date.fromordinal(max(1, end.toordinal() - 6))
    if start > end:
        raise ValueError("开始日期不能晚于结束日期。")
    # Beijing midnight falls eight hours before the UTC midnight of the same calendar date.
    epoch = date(1970, 1, 1)
    begin, finish = [(d - epoch).days * 86400 - 8 * 3600 for d in (start, end)]
    return start.isoformat(), end.isoformat(), begin, finish + 86400


def _name(row):
    display = row["display_name"]
    username = row["username"]
    return f"{display} (@{username})" if display and display != username else username


def workload(user, params):
    if user.get("role") not in ("admin", "agent"):
        raise PermissionError("仅主账户和代理可查看子账户工作量。")
    scope = str(params.get("agentId") or "").strip()
    own = user["role"] == "agent"
    if own and scope not in ("", str(user["id"])):
        raise PermissionError("仅可查看本代理所属子账户的工作量。")
    if own:
        scope = str(user["id"])
    tenant = None if scope in ("", "all", "main") else _id(scope)
    scoped = scope not in ("", "all")
    uid = _id(params["userId"]) if params.get("userId") else None
    store = str(params.get("store") or "").strip()
    start, end, begin, finish = _period(params)
    try:
        page = max(1, int(params.get("page", 1)))
        size = max(1, min(100, int(params.get("pageSize", 25))))
    except (TypeError, ValueError):
        raise ValueError("页码和每页条数需要填写整数。") from None

    with closing(shared.db()) as db:
        db.execute("BEGIN")
        where = "at>=? AND at<?"
        args = [begin, finish]
        if scoped:
            where += " AND agent_id IS ?"
            args.append(tenant)
        if own:
            account = db.execute(
                "SELECT created FROM users WHERE id=? AND role='agent' AND enabled=1", (tenant,)
            ).fetchone()
            if not account:
                raise PermissionError("代理账户不可用。")
            args[0] = max(args[0], account["created"])

        agents = {
            r["id"]: _name(r)
            for r in db.execute(
                "SELECT id,username,display_name FROM users WHERE role='agent'"
                + (" AND id=?" if own else ""),
                (tenant,) if own else (),
            )
        }
        owner_args = (tenant,) if scoped else ()
        users, active_in_period = {}, {}
        for person in db.execute(
            "SELECT id,parent_id,username,display_name,enabled,created FROM users WHERE role='staff'"
            + (" AND parent_id IS ?" if scoped else ""),
            owner_args,
        ):
            key = (person["parent_id"], person["id"])
            users[key] = _name(person) + ("" if person["enabled"] else "（停用）")
            if person["created"] < finish and (not own or account["created"] < finish):
                active_in_period[key] = users[key]
        stores = {
            r["id"]: r["name"] + ("（已移除）" if r["removed_at"] is not None else "")
            for r in db.execute(
                "SELECT id,name,removed_at FROM stores WHERE sandbox=0"
                + (" AND owner_agent_id IS ?" if scoped else "")
                + (" AND (removed_at IS NULL OR removed_at>=?)" if own else ""),
                (*owner_args, account["created"]) if own else owner_args,
            )
        }

        def tenant_name(aid):
            return "主工作台" if aid is None else agents.get(aid, f"已移除代理 #{aid}")

        # Historical options come only from the requested period and authorized workspace.
        # Choose the latest recorded labels, including people with only pending receipts.
        sources = _work_sources("at,agent_id,user_id,actor_name,store_id,store_name", where)
        for row in db.execute(
            f"""SELECT agent_id,user_id,actor_name,store_id,store_name,MAX(at) FROM ({sources})
                GROUP BY agent_id,user_id,store_id ORDER BY MAX(at) DESC""",
            args * (1 + len(PENDING)),
        ):
            aid = row["agent_id"]
            if aid is not None:
                agents.setdefault(aid, tenant_name(aid))
            users.setdefault((aid, row["user_id"]), row["actor_name"] or f"子账户 #{row['user_id']}")
            stores.setdefault(row["store_id"], row["store_name"] or row["store_id"])

        def recorded(field, value):
            condition = f"agent_id=? AND at>=? AND {field}=?"
            lookup = [tenant, account["created"], value]
            return db.execute(
                _work_sources("1", condition) + " LIMIT 1", lookup * (1 + len(PENDING))
            ).fetchone()

        if uid is not None:
            if own and (tenant, uid) not in users and not recorded("user_id", uid):
                raise PermissionError("当前账号无权查看所选子账户的工作量。")
            where += " AND user_id=?"
            args.append(uid)
        if store:
            if own and store not in stores and not recorded("store_id", store):
                raise PermissionError("当前账号无权查看所选店铺的工作量。")
            where += " AND store_id=?"
            args.append(store)
        pending = {
            key: db.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", args).fetchone()[0]
            for key, table in PENDING.items()
        }
        pending["pendingStock"] = 0
        pending["pendingPriceItems"] = 0
        pending["unresolved"] = []
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='catalog_queue'").fetchone():
            for r in db.execute("""SELECT agent_id,user_id,actor_name,kind,state,count(*) n FROM catalog_queue
                    WHERE actor_role='staff' AND state IN ('waiting','dispatch','checking','review') AND """+
                    where+" GROUP BY agent_id,user_id,kind,state",args):
                if r["state"]!="review":
                    pending["pendingStock" if r["kind"]=="stock" else "pendingPriceItems"] += r["n"]
                pending["unresolved"].append({"actorName":r["actor_name"],"agentName":tenant_name(r["agent_id"]),
                    "userId":r["user_id"],"kind":r["kind"],"state":r["state"],"qty":r["n"]})
            pending["pendingStock"] += db.execute("""SELECT count(*) FROM (
                SELECT c.created at,c.owner agent_id,c.user_id,c.store_id FROM catalog_stock_checks c
                JOIN catalog_stock_targets t USING(receipt) WHERE c.user_id IS NOT NULL AND c.finished=0
                AND t.state='pending' AND t.sent=1) WHERE """+where,args).fetchone()[0]
        query = " FROM catalog_work_units WHERE " + CONFIRMED + " AND " + where
        sums = ",".join(f"SUM(CASE WHEN kind='{k}' THEN qty ELSE 0 END) AS {k}" for k in KINDS)
        zero = dict.fromkeys(KINDS, 0)
        summary = zero.copy()
        daily_users, days, people = [], {}, {}
        for row in db.execute(
            f"SELECT {DAY} AS day,agent_id,user_id,actor_name,MAX(id),{sums}"
            + query
            + " GROUP BY day,agent_id,user_id ORDER BY day DESC,agent_id,user_id",
            args,
        ):
            day, aid, staff = row["day"], row["agent_id"], row["user_id"]
            who = {
                "userId": staff,
                "actorName": row["actor_name"] or f"子账户 #{staff}",
                "agentId": aid,
                "agentName": tenant_name(aid),
            }
            daily_users.append({"day": day, **who, **{k: row[k] for k in KINDS}})
            group = people.setdefault((aid, staff), {**who, **zero})
            day_row = days.setdefault(day, {"day": day, **zero})
            for k in KINDS:
                summary[k] += row[k]
                group[k] += row[k]
                day_row[k] += row[k]
        if not store:
            for (aid, staff), name in active_in_period.items():
                if uid is None or uid == staff:
                    people.setdefault(
                        (aid, staff),
                        {
                            "userId": staff,
                            "actorName": name,
                            "agentId": aid,
                            "agentName": tenant_name(aid),
                            **zero,
                        },
                    )

        total = db.execute("SELECT COUNT(*)" + query, args).fetchone()[0]
        page = min(page, max(1, (total + size - 1) // size))
        records = [
            {**dict(r), "agentName": tenant_name(r["agentId"])}
            for r in db.execute(
                f"""SELECT id,at,{DAY} AS day,agent_id AS agentId,user_id AS userId,actor_name AS actorName,
                    store_id AS storeId,store_name AS storeName,kind,qty"""
                + query
                + " ORDER BY at DESC,id DESC LIMIT ? OFFSET ?",
                [*args, size, (page - 1) * size],
            )
        ]

    return {
        "startDate": start,
        "endDate": end,
        "summary": summary,
        **pending,
        "byDay": list(days.values()),
        "byUser": list(people.values()),
        "dailyUsers": daily_users,
        "items": records,
        "total": total,
        "page": page,
        "pageSize": size,
        "options": {
            "agents": [{"id": k, "name": v} for k, v in sorted(agents.items())],
            "users": [
                {"id": k, "name": v, "agentId": a}
                for (a, k), v in sorted(users.items(), key=lambda item: (item[1], item[0][1]))
            ],
            "stores": [
                {"id": k, "name": v} for k, v in sorted(stores.items(), key=lambda item: (item[1], item[0]))
            ],
        },
    }


def sync_price_work(db, ref=None):
    """A quarantined upload can reach its exact target later, after its first receipt."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='users'").fetchone():
        return
    where = "WHERE ref=?" if ref else ""
    rows = db.execute(f"""WITH outcome AS (
        SELECT ref,part,sum(state='applied') qty,sum(state IN ('queued','pending','sending','visible')) unsettled
          FROM catalog_price_targets {where} GROUP BY ref,part)
        SELECT b.store_id,s.name,b.owner,b.task,j.created,j.user_id,j.actor_name,t.qty,t.unsettled
        FROM outcome t JOIN catalog_price_batches b USING(ref,part)
        JOIN jobs j ON j.id=b.job_id AND j.agent_id IS b.owner
        JOIN users a ON a.id=j.user_id AND a.role='staff' AND a.parent_id IS b.owner AND a.created<=j.created
        JOIN stores s ON s.id=b.store_id AND s.owner_agent_id IS b.owner AND s.sandbox=0
        AND s.connection_version=b.version
        WHERE b.task IS NOT NULL AND t.qty>0
        AND NOT EXISTS (SELECT 1 FROM catalog_price_batches o WHERE o.store_id=b.store_id
                         AND o.task=b.task AND o.rowid<>b.rowid)
        AND NOT EXISTS (SELECT 1 FROM catalog_price_duplicates d WHERE d.ref=b.ref AND d.part=b.part)""",
        (ref,) if ref else ()).fetchall()
    for row in rows:
        key = "wb-upload:"+str(row["task"])
        actor = tuple(row[k] for k in ("created","owner","user_id","actor_name","store_id","name"))
        shared.record_catalog_work(db,actor,"price",key,row["qty"])
        if not row["unsettled"]:
            db.execute("""DELETE FROM catalog_work_price_tasks WHERE store_id=? AND task_id=?
                          AND agent_id IS ? AND user_id=?""",
                       (row["store_id"],row["task"],row["owner"],row["user_id"]))
        db.execute("""UPDATE catalog_work_units SET qty=? WHERE kind='price' AND store_id=? AND receipt=?
                     AND agent_id IS ? AND user_id=? AND qty<?""",
                   (row["qty"],row["store_id"],key,row["owner"],row["user_id"],row["qty"]))


def repair_history():
    """Only recover work with an unambiguous employee, request and verified outcome."""
    with closing(shared.db()) as db,db:
        marker = "catalog_staff_verified_v2"
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM settings WHERE key=?",(marker,)).fetchone():
            return
        sync_price_work(db)
        db.execute("""INSERT OR IGNORE INTO catalog_work_units
            (at,agent_id,user_id,actor_name,store_id,store_name,actor_role,kind,receipt,qty)
            SELECT c.created,c.owner,c.user_id,c.actor_name,c.store_id,c.store_name,'staff','stock',
                   c.receipt||':'||t.cid,1 FROM catalog_stock_checks c JOIN catalog_stock_targets t USING(receipt)
            WHERE c.user_id IS NOT NULL AND c.accepted=1 AND t.sent=1 AND t.state='ok'
            AND t.target=t.observed AND t.previous IS NULL""")
        # Only a complete live pre-check proves a transition if the trash snapshot lacks its timestamp.
        jobs = db.execute("""SELECT c.job_id,c.note,count(*) n,s.name FROM catalog_card_checks c
                   JOIN stores s ON s.id=c.store_id AND s.owner_agent_id IS c.agent_id AND s.sandbox=0
                        AND s.connection_version=c.version
                   JOIN jobs j ON j.id=c.job_id AND j.agent_id IS c.agent_id
                   JOIN users a ON a.id=j.user_id AND a.role='staff' AND a.parent_id IS j.agent_id AND a.created<=j.created
                   WHERE c.trash=1 GROUP BY c.job_id HAVING count(*)=sum(c.state='confirmed')""").fetchall()
        for job in jobs:
            if not job["note"].startswith("已核对清零范围内 {} 件商品的 FBS 仓库存。".format(job["n"])) or "未取得明确回执" in job["note"]:
                continue
            for row in db.execute("""SELECT c.*,j.user_id,j.actor_name FROM catalog_card_checks c JOIN jobs j ON j.id=c.job_id
                    WHERE c.job_id=? AND NOT EXISTS(SELECT 1 FROM catalog_work_units u
                    WHERE u.store_id=c.store_id AND u.kind='trash' AND abs(u.at-c.submitted)<=1800
                      AND u.receipt LIKE 'wb-trash:'||c.nm||':%')
                    AND NOT EXISTS(SELECT 1 FROM catalog_work_trash_pending p WHERE p.store_id=c.store_id AND p.nm=c.nm)
                    AND NOT EXISTS(SELECT 1 FROM catalog_card_checks x WHERE x.store_id=c.store_id
                    AND x.nm=c.nm AND x.job_id<>c.job_id AND abs(x.submitted-c.submitted)<=1800)""",(job["job_id"],)):
                snapshot = (int(row["submitted"]),row["agent_id"],row["user_id"],row["actor_name"],row["store_id"],job["name"])
                shared.record_catalog_work(db,snapshot,"trash","move:{}:{}".format(row["job_id"],row["nm"]),1)
        db.execute("INSERT INTO settings(key,value) VALUES(?,'1')",(marker,))
