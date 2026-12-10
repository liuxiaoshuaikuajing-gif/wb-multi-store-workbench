"""Search and paginate local workbench records."""

import re
from contextlib import closing

import shared


def query_page(conn, params, *, columns, source, where, args, searchable, order):
    try:
        requested = max(1, int(params.get("page", 1)))
        size = max(1, min(100, int(params.get("pageSize", 10))))
    except (ValueError, TypeError):
        raise ValueError("页码和每页条数需要填写整数。") from None
    term = params.get("search", "").strip()
    args = list(args)
    if term:
        # Column expressions are defined by the caller. Input is literal, including '%' and '_'.
        match = " OR ".join("instr(lower(" + expr + "), lower(?)) > 0" for expr in searchable)
        args.extend([term] * len(searchable))
        # The browser may display the same Beijing date as 2026/12/2 while the DB uses 2026-12-02.
        date = re.fullmatch(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})([ T][\d:]+)?", term)
        if date:
            year, month, day, clock = date.groups()
            iso = f"{year}-{month.zfill(2)}-{day.zfill(2)}" + (clock or "").replace("T", " ")
            if iso != term:
                match = match + " OR " + match
                args.extend([iso] * len(searchable))
        where += " AND (" + match + ")"
    query = " FROM " + source + " WHERE " + where
    # Read count and rows from the same snapshot while background jobs keep recording events.
    conn.execute("BEGIN")
    total = conn.execute("SELECT count(*)" + query, args).fetchone()[0]
    page = min(requested, max(1, (total + size - 1) // size))
    rows = conn.execute(
        "SELECT " + columns + query + " ORDER BY " + order + " LIMIT ? OFFSET ?",
        args + [size, (page - 1) * size],
    )
    return {"items": [dict(row) for row in rows], "page": page, "pageSize": size, "total": total}


def log_page(section, store, params, allowed_stores=None, user=None):
    actor_filter = str(params.get("actor") or "").strip()
    agent_filter = str(params.get("agentId") or "").strip()
    user_role = user.get("role") if user else "admin"
    user_tid = (user.get("id") if user_role == "agent" else user.get("parentId")) if user else None
    with closing(shared.db()) as conn:
        if section == "jobs":
            where = "1"
            args = []
            if user_role == "agent":
                where += " AND agent_id=?"
                args.append(int(user["id"]))
            elif user_role == "staff":
                if user_tid is None:
                    where += " AND agent_id IS NULL"
                else:
                    where += " AND agent_id=?"
                    args.append(int(user_tid))
            elif agent_filter == "main":
                where += " AND agent_id IS NULL"
            elif agent_filter.isdigit():
                where += " AND agent_id=?"
                args.append(int(agent_filter))
            if actor_filter.isdigit():
                where += " AND user_id=?"
                args.append(int(actor_filter))
            return query_page(
                conn,
                params,
                columns="*",
                source="jobs",
                where=where,
                args=args,
                order="id DESC",
                searchable=(
                    "id",
                    "kind",
                    "state",
                    "detail",
                    "actor_name",
                    "datetime(created,'unixepoch','+8 hours')",
                    "datetime(finished,'unixepoch','+8 hours')",
                ),
            )
        if section == "events":
            source = "events r"
            where = "1"
            order = "r.id DESC"
            fields = ("r.action", "r.detail", "r.level", "r.actor_name", "datetime(r.at,'unixepoch','+8 hours')")
        elif section == "issues":
            source = "order_sync_issues r"
            where = "s.removed_at IS NULL"
            order = "r.created_at DESC,r.store_id,r.stage,r.item"
            fields = ("r.stage", "r.item", "r.message", "replace(r.created_at,'T',' ')")
        else:
            raise ValueError("未知的操作日志类型。")
        args = []
        if store:
            where += " AND s.id=? AND s.removed_at IS NULL"
            args.append(store)
        elif allowed_stores is not None:
            ids = list(map(str, allowed_stores))
            if not ids:
                if section == "events" and user and user.get("id") is not None:
                    where += " AND r.user_id=?"
                    args.append(int(user["id"]))
                else:
                    where += " AND 0"
            else:
                ph = ",".join("?" for _ in ids)
                if section == "events" and user and user_role == "agent":
                    where += f" AND (s.id IN ({ph}) OR r.agent_id=? OR r.user_id=?)"
                    args.extend([*ids, int(user["id"]), int(user["id"])])
                elif section == "events" and user and user.get("id") is not None:
                    where += f" AND ((s.id IN ({ph}) AND s.sandbox=0 AND s.removed_at IS NULL) OR r.user_id=?)"
                    args.extend([*ids, int(user["id"])])
                else:
                    where += f" AND s.id IN ({ph}) AND s.sandbox=0 AND s.removed_at IS NULL"
                    args.extend(ids)
        else:
            where += " AND (s.id IS NULL OR s.sandbox=0)"
        if section == "events":
            if user_role == "agent":
                where += " AND (r.agent_id=? OR r.user_id=? OR s.owner_agent_id=?)"
                args.extend([int(user["id"]), int(user["id"]), int(user["id"])])
            elif user_role == "admin":
                if agent_filter == "main":
                    where += " AND r.agent_id IS NULL AND (s.owner_agent_id IS NULL)"
                elif agent_filter.isdigit():
                    where += " AND (r.agent_id=? OR s.owner_agent_id=?)"
                    args.extend([int(agent_filter), int(agent_filter)])
            if actor_filter == "staff":
                where += " AND r.actor_role='staff'"
            elif actor_filter == "agent":
                where += " AND r.actor_role='agent'"
            elif actor_filter == "admin":
                where += " AND r.actor_role='admin'"
            elif actor_filter.isdigit():
                where += " AND r.user_id=?"
                args.append(int(actor_filter))
        return query_page(
            conn,
            params,
            columns="r.*,s.name AS store_name,s.owner_agent_id AS store_agent_id",
            source=source + " LEFT JOIN stores s ON s.id=r.store_id",
            where=where,
            args=args,
            searchable=fields + ("r.store_id", "s.name"),
            order=order,
        )
