"""Local multi-user accounts, session cookies, per-store/feature RBAC, and arbitration extension tokens."""

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import time
from contextlib import closing

import shared

SESSION_TTL = 7 * 24 * 3600
PBKDF2_ITERS = 200_000
FEATURES = (
    ("overview", "运营总览"),
    ("orders", "FBS 订单"),
    ("purchase_pay", "1688 免密付款（需同时开通 FBS 订单）"),
    ("listings", "商品上架与折扣"),
    ("products", "线上商品管理"),
    ("promotions", "促销活动"),
    ("messages", "评价与提问"),
    ("rights", "侵权投诉"),
    ("stores", "店铺管理"),
    ("settings", "飞书与定时任务"),
    ("logs", "操作日志"),
)
FEATURE_KEYS = tuple(k for k, _ in FEATURES)
DEFAULT_STAFF_FEATURES = ("overview", "orders", "listings", "messages", "rights", "logs")


def init():
    with closing(shared.db()) as c, c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS users(
                id INTEGER PRIMARY KEY,
                username TEXT UNIQUE NOT NULL,
                display_name TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'staff',
                password_hash TEXT NOT NULL,
                permissions TEXT NOT NULL DEFAULT '[]',
                store_scope TEXT NOT NULL DEFAULT 'selected',
                allowed_stores TEXT NOT NULL DEFAULT '[]',
                enabled INTEGER NOT NULL DEFAULT 1,
                parent_id INTEGER,
                created INTEGER NOT NULL,
                updated INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS agent_branding(
                agent_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                slug TEXT UNIQUE,
                domain TEXT UNIQUE,
                brand_name TEXT NOT NULL DEFAULT '',
                brand_sub TEXT NOT NULL DEFAULT '',
                brand_mark TEXT NOT NULL DEFAULT '',
                accent_color TEXT NOT NULL DEFAULT '',
                footer_text TEXT NOT NULL DEFAULT '',
                updated INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS user_id_counter(
                singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                last_id INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS user_sessions(
                digest TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                expires INTEGER NOT NULL,
                created INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS arbitration_tokens(
                digest TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                label TEXT NOT NULL DEFAULT '',
                created INTEGER NOT NULL,
                last_used INTEGER
            );
            """
        )
        c.execute("DELETE FROM user_sessions WHERE expires<=?", (int(time.time()),))
        ucols = {r["name"] for r in c.execute("PRAGMA table_info(users)")}
        if "parent_id" not in ucols:
            c.execute("ALTER TABLE users ADD COLUMN parent_id INTEGER")
        if not c.execute("SELECT 1 FROM user_id_counter").fetchone():
            # Deleted staff and agents can still own historical work. Reserve their IDs on upgrade.
            last_id = 0
            for table, fields in (
                ("users", ("id", "parent_id")),
                ("events", ("user_id", "agent_id")),
                ("jobs", ("user_id", "agent_id")),
                ("stores", ("owner_agent_id",)),
                ("agent_settings", ("agent_id",)),
                ("catalog_work_units", ("user_id", "agent_id")),
            ):
                columns = {row["name"] for row in c.execute(f"PRAGMA table_info({table})")}
                for field in fields:
                    if field in columns:
                        largest = c.execute(f"SELECT MAX({field}) FROM {table}").fetchone()[0]
                        last_id = max(last_id, largest or 0)
            c.execute("INSERT INTO user_id_counter VALUES(1,?)", (last_id,))


def _next_user_id(c):
    c.execute("""UPDATE user_id_counter
                 SET last_id=MAX(last_id, COALESCE((SELECT MAX(id) FROM users), 0))+1 WHERE singleton=1""")
    return c.execute("SELECT last_id FROM user_id_counter WHERE singleton=1").fetchone()[0]


def is_configured():
    with closing(shared.db()) as c:
        try:
            return bool(c.execute("SELECT 1 FROM users WHERE enabled=1 LIMIT 1").fetchone())
        except sqlite3.OperationalError:
            return False


def _hash_password(password):
    if not isinstance(password, str) or len(password) < 6 or len(password) > 128:
        raise ValueError("密码长度须为 6 至 128 个字符。")
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERS)
    return "pbkdf2_sha256$%d$%s$%s" % (PBKDF2_ITERS, salt.hex(), dk.hex())


def _verify_password(password, encoded):
    try:
        scheme, iters_s, salt_hex, hash_hex = str(encoded).split("$", 3)
        if scheme != "pbkdf2_sha256":
            return False
        iters = int(iters_s)
        if iters < 10_000:
            return False
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(hash_hex)
        actual = hashlib.pbkdf2_hmac("sha256", str(password).encode("utf-8"), salt, iters)
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def _clean_username(name):
    name = str(name or "").strip()
    if not name or len(name) < 2 or len(name) > 50 or any(ord(ch) < 32 or ch.isspace() for ch in name):
        raise ValueError("用户名须为 2 至 50 个非空白字符。")
    return name


def _clean_permissions(perms):
    if perms is None:
        return list(DEFAULT_STAFF_FEATURES)
    if not isinstance(perms, list):
        raise ValueError("功能权限格式不正确。")
    cleaned = []
    for p in perms:
        if p in FEATURE_KEYS and p not in cleaned:
            cleaned.append(p)
    return cleaned


def _clean_store_scope(scope, store_ids):
    scope = "all" if scope == "all" else "selected"
    if scope == "all":
        return "all", []
    if store_ids is None:
        return "selected", []
    if not isinstance(store_ids, list):
        raise ValueError("店铺权限格式不正确。")
    cleaned = [str(s).strip() for s in store_ids if isinstance(s, str) and str(s).strip()]
    return "selected", list(dict.fromkeys(cleaned))


def tenant_id(user):
    if not user:
        return None
    if user.get("role") == "agent":
        return user.get("id")
    if user.get("role") == "staff":
        return user.get("parentId")
    return None


def _clean_branding_dict(data):
    slug = str(data.get("slug") or "").strip().lower()
    if slug and not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,31}", slug):
        raise ValueError("品牌标识（slug）须为 2 至 32 位小写字母、数字或连字符。")
    domain = str(data.get("domain") or "").strip().lower().split(":", 1)[0]
    if domain and not re.fullmatch(r"[a-z0-9.-]{3,120}", domain):
        raise ValueError("专属域名格式不正确。")
    color = str(data.get("accentColor") or "").strip()
    if color and not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
        raise ValueError("主题色须为 #RRGGBB 十六进制颜色值。")
    return {
        "slug": slug or None,
        "domain": domain or None,
        "brand_name": str(data.get("brandName") or "").strip()[:40],
        "brand_sub": str(data.get("brandSub") or "").strip()[:60],
        "brand_mark": str(data.get("brandMark") or "").strip()[:4],
        "accent_color": color,
        "footer_text": str(data.get("footerText") or "").strip()[:60],
    }


def _branding_payload(row):
    if not row:
        return None
    name = row["brand_name"] or ""
    sub = row["brand_sub"] or ""
    mark = row["brand_mark"] or ""
    color = row["accent_color"] or ""
    footer = row["footer_text"] or ""
    if not any((name, sub, mark, color, footer, row["slug"], row["domain"])):
        return None
    return {
        "agentId": row["agent_id"],
        "slug": row["slug"] or "",
        "domain": row["domain"] or "",
        "brandName": name or "WB Desk",
        "brandSub": sub or "多店铺运营工作台",
        "brandMark": mark or (name[:2] if name else "wb"),
        "accentColor": color,
        "footerText": footer or ((name + " · 独立运营空间") if name else "多店铺运营空间"),
        "whiteLabel": True,
    }


def get_agent_branding(agent_id):
    with closing(shared.db()) as c:
        row = c.execute("SELECT * FROM agent_branding WHERE agent_id=?", (int(agent_id),)).fetchone()
    return _branding_payload(row)


def save_agent_branding(agent_id, data):
    aid = int(agent_id)
    cleaned = _clean_branding_dict(data or {})
    now = int(time.time())
    with closing(shared.db()) as c, c:
        agent = c.execute("SELECT id,username FROM users WHERE id=? AND role='agent'", (aid,)).fetchone()
        if not agent:
            raise ValueError("找不到该代理账户。")
        try:
            c.execute(
                """INSERT INTO agent_branding(agent_id,slug,domain,brand_name,brand_sub,brand_mark,accent_color,footer_text,updated)
                   VALUES(?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(agent_id) DO UPDATE SET
                     slug=excluded.slug, domain=excluded.domain, brand_name=excluded.brand_name,
                     brand_sub=excluded.brand_sub, brand_mark=excluded.brand_mark,
                     accent_color=excluded.accent_color, footer_text=excluded.footer_text, updated=excluded.updated""",
                (
                    aid,
                    cleaned["slug"],
                    cleaned["domain"],
                    cleaned["brand_name"],
                    cleaned["brand_sub"],
                    cleaned["brand_mark"],
                    cleaned["accent_color"],
                    cleaned["footer_text"],
                    now,
                ),
            )
        except sqlite3.IntegrityError:
            raise ValueError("该品牌标识（slug）或专属域名已被其他代理占用。") from None
    shared.event("配置代理贴牌", "%s -> %s" % (agent["username"], cleaned["brand_name"] or "默认样式"))
    return get_agent_branding(aid)


def resolve_branding(user=None, host="", brand_slug=""):
    tid = tenant_id(user) if user else None
    try:
        with closing(shared.db()) as c:
            if tid is not None:
                row = c.execute(
                    """SELECT b.* FROM agent_branding b JOIN users u ON u.id=b.agent_id
                       WHERE b.agent_id=? AND u.role='agent'""",
                    (int(tid),),
                ).fetchone()
                return _branding_payload(row)
            if user and user.get("role") == "admin":
                return None
            slug = str(brand_slug or "").strip().lower()
            if slug:
                row = c.execute(
                    """SELECT b.* FROM agent_branding b JOIN users u ON u.id=b.agent_id
                       WHERE b.slug=? AND u.role='agent' AND u.enabled=1""",
                    (slug,),
                ).fetchone()
                if row:
                    return _branding_payload(row)
            clean_host = str(host or "").strip().lower().split(":", 1)[0]
            if clean_host:
                row = c.execute(
                    """SELECT b.* FROM agent_branding b JOIN users u ON u.id=b.agent_id
                       WHERE b.domain=? AND u.role='agent' AND u.enabled=1""",
                    (clean_host,),
                ).fetchone()
                if row:
                    return _branding_payload(row)
    except sqlite3.OperationalError:
        return None
    return None


def _public_user(row):
    is_owner = row["role"] in ("admin", "agent")
    perms = list(FEATURE_KEYS) if is_owner else json.loads(row["permissions"] or "[]")
    scope = "all" if is_owner else (row["store_scope"] or "selected")
    allowed = [] if scope == "all" else json.loads(row["allowed_stores"] or "[]")
    pid = row["parent_id"] if "parent_id" in row.keys() else None
    return {
        "id": row["id"],
        "username": row["username"],
        "displayName": row["display_name"],
        "role": row["role"],
        "parentId": pid,
        "tenantId": row["id"] if row["role"] == "agent" else pid,
        "permissions": perms,
        "storeScope": scope,
        "allowedStores": allowed,
        "enabled": bool(row["enabled"]),
        "created": row["created"],
        "updated": row["updated"],
    }


def list_users(acting_user=None, include_agents=False):
    with closing(shared.db()) as c:
        if acting_user and acting_user.get("role") == "agent":
            rows = c.execute(
                "SELECT * FROM users WHERE role='staff' AND parent_id=? ORDER BY id ASC",
                (int(acting_user["id"]),),
            ).fetchall()
            return [_public_user(r) for r in rows]
        parents = {
            r["id"]: r["display_name"]
            for r in c.execute("SELECT id,display_name FROM users WHERE role='agent'").fetchall()
        }
        sql = "SELECT * FROM users" + ("" if include_agents else " WHERE role<>'agent'")
        sql += " ORDER BY (role='admin') DESC, COALESCE(parent_id,0) ASC, id ASC"
        rows = c.execute(sql).fetchall()
    out = []
    for r in rows:
        item = _public_user(r)
        item["parentName"] = parents.get(item["parentId"], "") if item.get("parentId") else ""
        out.append(item)
    return out


def list_agents_summary():
    with closing(shared.db()) as c:
        agents = c.execute("SELECT * FROM users WHERE role='agent' ORDER BY id ASC").fetchall()
        brandings = {
            r["agent_id"]: _branding_payload(r)
            for r in c.execute("SELECT * FROM agent_branding").fetchall()
        }
        store_counts = dict(
            c.execute(
                "SELECT owner_agent_id, COUNT(*) FROM stores WHERE removed_at IS NULL AND owner_agent_id IS NOT NULL GROUP BY owner_agent_id"
            ).fetchall()
        )
        staff_counts = dict(
            c.execute(
                "SELECT parent_id, COUNT(*) FROM users WHERE role='staff' AND parent_id IS NOT NULL GROUP BY parent_id"
            ).fetchall()
        )
        order_counts = (
            dict(
                c.execute(
                    """SELECT s.owner_agent_id, COUNT(*)
                       FROM wb_orders o JOIN stores s ON s.id=o.store_id
                       WHERE s.removed_at IS NULL AND s.owner_agent_id IS NOT NULL AND o.is_canceled=0
                       GROUP BY s.owner_agent_id"""
                ).fetchall()
            )
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_orders'").fetchone()
            else {}
        )
        case_counts = (
            dict(
                c.execute(
                    """SELECT s.owner_agent_id, COUNT(*)
                       FROM rights_cases r JOIN stores s ON s.id=r.store_id
                       WHERE s.removed_at IS NULL AND s.owner_agent_id IS NOT NULL
                       GROUP BY s.owner_agent_id"""
                ).fetchall()
            )
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='rights_cases'").fetchone()
            else {}
        )
    out = []
    for r in agents:
        u = _public_user(r)
        aid = u["id"]
        u["branding"] = brandings.get(aid)
        u["stats"] = {
            "stores": store_counts.get(aid, 0),
            "staff": staff_counts.get(aid, 0),
            "orders": order_counts.get(aid, 0),
            "cases": case_counts.get(aid, 0),
        }
        out.append(u)
    return out


def agent_detail(agent_id):
    aid = int(agent_id)
    with closing(shared.db()) as c:
        row = c.execute("SELECT * FROM users WHERE id=? AND role='agent'", (aid,)).fetchone()
        if not row:
            raise ValueError("找不到该代理账户。")
        stores = [
            dict(r)
            for r in c.execute(
                """SELECT id,name,sandbox,readonly,scopes,expires,checked,store_group
                   FROM stores WHERE removed_at IS NULL AND owner_agent_id=? ORDER BY name COLLATE NOCASE""",
                (aid,),
            ).fetchall()
        ]
        staff = [
            _public_user(r)
            for r in c.execute("SELECT * FROM users WHERE role='staff' AND parent_id=? ORDER BY id ASC", (aid,)).fetchall()
        ]
        orders_total = (
            c.execute(
                """SELECT COUNT(*) FROM wb_orders o JOIN stores s ON s.id=o.store_id
                   WHERE s.removed_at IS NULL AND s.owner_agent_id=? AND o.is_canceled=0""",
                (aid,),
            ).fetchone()[0]
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_orders'").fetchone()
            else 0
        )
        cases_total = (
            c.execute(
                """SELECT COUNT(*) FROM rights_cases r JOIN stores s ON s.id=r.store_id
                   WHERE s.removed_at IS NULL AND s.owner_agent_id=?""",
                (aid,),
            ).fetchone()[0]
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='rights_cases'").fetchone()
            else 0
        )
    return {
        "agent": _public_user(row),
        "branding": get_agent_branding(aid),
        "stores": stores,
        "staff": staff,
        "stats": {"stores": len(stores), "staff": len(staff), "orders": orders_total, "cases": cases_total},
    }


def setup_admin(username, password, display_name=""):
    username = _clean_username(username)
    display = str(display_name or username).strip()[:60] or username
    pw_hash = _hash_password(password)
    now = int(time.time())
    with closing(shared.db()) as c, c:
        c.execute("BEGIN IMMEDIATE")
        if c.execute("SELECT 1 FROM users LIMIT 1").fetchone():
            raise ValueError("总账户已初始化，请使用管理员登录后管理账号。")
        uid = c.execute(
            """INSERT INTO users(id,username,display_name,role,password_hash,permissions,store_scope,allowed_stores,enabled,created,updated)
               VALUES(?,?,?,'admin',?,?,'all','[]',1,?,?)""",
            (_next_user_id(c), username, display, pw_hash, json.dumps(list(FEATURE_KEYS)), now, now),
        ).lastrowid
        row = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    shared.event("初始化总账户", username)
    return _public_user(row)


def save_user(data, acting_user_id=None, acting_user=None):
    actor_role = acting_user.get("role") if acting_user else "admin"
    actor_uid = acting_user.get("id") if acting_user else acting_user_id
    if actor_role not in ("admin", "agent"):
        raise PermissionError("当前账号无权管理用户。")
    uid = data.get("id")
    now = int(time.time())
    if uid in (None, ""):
        username = _clean_username(data.get("username"))
        display = str(data.get("displayName") or username).strip()[:60] or username
        pw_hash = _hash_password(data.get("password"))
        req_role = data.get("role") or "staff"
        if actor_role == "agent":
            role = "staff"
            parent_id = int(actor_uid)
        else:
            role = req_role if req_role in ("admin", "agent", "staff") else "staff"
            raw_pid = data.get("parentId")
            parent_id = int(raw_pid) if (role == "staff" and raw_pid not in (None, "")) else None
        is_owner_role = role in ("admin", "agent")
        perms = list(FEATURE_KEYS) if is_owner_role else _clean_permissions(data.get("permissions"))
        scope, allowed = (
            ("all", []) if is_owner_role else _clean_store_scope(data.get("storeScope"), data.get("allowedStores"))
        )
        enabled = 1 if data.get("enabled", True) else 0
        with closing(shared.db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            if c.execute("SELECT 1 FROM users WHERE lower(username)=lower(?)", (username,)).fetchone():
                raise ValueError("用户名已存在。")
            if parent_id is not None:
                parent_row = c.execute(
                    "SELECT id FROM users WHERE id=? AND role='agent'", (parent_id,)
                ).fetchone()
                if not parent_row:
                    raise ValueError("所属代理账户不存在。")
            if role == "staff" and allowed:
                owned_ph = ",".join("?" for _ in allowed)
                if parent_id is None:
                    owned_rows = c.execute(
                        f"SELECT id FROM stores WHERE removed_at IS NULL AND owner_agent_id IS NULL AND id IN ({owned_ph})",
                        allowed,
                    ).fetchall()
                else:
                    owned_rows = c.execute(
                        f"SELECT id FROM stores WHERE removed_at IS NULL AND owner_agent_id=? AND id IN ({owned_ph})",
                        [parent_id, *allowed],
                    ).fetchall()
                owned_set = {r[0] for r in owned_rows}
                allowed = [sid for sid in allowed if sid in owned_set]
            new_id = c.execute(
                """INSERT INTO users(id,username,display_name,role,password_hash,permissions,store_scope,allowed_stores,enabled,parent_id,created,updated)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    _next_user_id(c),
                    username,
                    display,
                    role,
                    pw_hash,
                    json.dumps(perms),
                    scope,
                    json.dumps(allowed),
                    enabled,
                    parent_id,
                    now,
                    now,
                ),
            ).lastrowid
            row = c.execute("SELECT * FROM users WHERE id=?", (new_id,)).fetchone()
        role_label = {"admin": "总管理员", "agent": "代理主账户", "staff": "子账户"}[role]
        shared.event("新增工作台账号", "%s（%s）" % (username, role_label))
        return _public_user(row)

    uid = int(uid)
    with closing(shared.db()) as c, c:
        old = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        if not old:
            raise ValueError("找不到该用户账号。")
        old_pid = old["parent_id"] if "parent_id" in old.keys() else None
        if actor_role == "agent" and (old["role"] != "staff" or old_pid != int(actor_uid)):
            raise PermissionError("代理账户仅可管理自己名下的子账户。")
        role = old["role"]
        if actor_role == "admin" and "role" in data and data["role"] in ("admin", "agent", "staff"):
            if old["role"] == "admin" and data["role"] != "admin":
                other_admins = c.execute(
                    "SELECT COUNT(*) FROM users WHERE role='admin' AND enabled=1 AND id<>?", (uid,)
                ).fetchone()[0]
                if not other_admins:
                    raise ValueError("系统至少须保留一个启用的总账户。")
            if old["role"] == "agent" and data["role"] != "agent":
                raise ValueError("代理账户不可降级为其他角色。")
            role = data["role"]
        display = str(data.get("displayName") if "displayName" in data else old["display_name"]).strip()[:60]
        if not display:
            display = old["username"]
        enabled = int(bool(data["enabled"])) if "enabled" in data else old["enabled"]
        if old["role"] == "admin" and not enabled:
            other_admins = c.execute(
                "SELECT COUNT(*) FROM users WHERE role='admin' AND enabled=1 AND id<>?", (uid,)
            ).fetchone()[0]
            if not other_admins:
                raise ValueError("不能停用最后一个启用的总账户。")
        if actor_uid and uid == actor_uid and not enabled:
            raise ValueError("不能停用当前正在使用的账号。")
        pw_hash = old["password_hash"]
        if data.get("password"):
            pw_hash = _hash_password(data["password"])
        is_owner_role = role in ("admin", "agent")
        perms = (
            list(FEATURE_KEYS)
            if is_owner_role
            else _clean_permissions(
                data["permissions"] if "permissions" in data else json.loads(old["permissions"] or "[]")
            )
        )
        scope, allowed = (
            ("all", [])
            if is_owner_role
            else _clean_store_scope(
                data.get("storeScope", old["store_scope"]),
                data.get("allowedStores") if "allowedStores" in data else json.loads(old["allowed_stores"] or "[]"),
            )
        )
        if actor_role == "agent" and allowed:
            ph = ",".join("?" for _ in allowed)
            owned = {
                r[0]
                for r in c.execute(
                    f"SELECT id FROM stores WHERE removed_at IS NULL AND owner_agent_id=? AND id IN ({ph})",
                    [int(actor_uid), *allowed],
                ).fetchall()
            }
            allowed = [sid for sid in allowed if sid in owned]
        c.execute(
            """UPDATE users SET display_name=?,role=?,password_hash=?,permissions=?,store_scope=?,allowed_stores=?,enabled=?,updated=?
               WHERE id=?""",
            (display, role, pw_hash, json.dumps(perms), scope, json.dumps(allowed), enabled, now, uid),
        )
        if not enabled or data.get("password"):
            c.execute("DELETE FROM user_sessions WHERE user_id=?", (uid,))
            if role == "agent" and not enabled:
                c.execute(
                    "DELETE FROM user_sessions WHERE user_id IN (SELECT id FROM users WHERE parent_id=?)", (uid,)
                )
        if not enabled:
            c.execute("DELETE FROM arbitration_tokens WHERE user_id=?", (uid,))
        row = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    shared.event("更新工作台账号", "%s（%s）" % (old["username"], "启用" if enabled else "停用"))
    return _public_user(row)


def delete_user(user_id, acting_user_id=None, acting_user=None):
    actor_role = acting_user.get("role") if acting_user else "admin"
    actor_uid = acting_user.get("id") if acting_user else acting_user_id
    if actor_role not in ("admin", "agent"):
        raise PermissionError("当前账号无权删除用户。")
    uid = int(user_id)
    if actor_uid and uid == actor_uid:
        raise ValueError("不能删除当前正在登录的账号。")
    with closing(shared.db()) as c, c:
        row = c.execute("SELECT username,role,parent_id FROM users WHERE id=?", (uid,)).fetchone()
        if not row:
            raise ValueError("找不到该用户账号。")
        if actor_role == "agent" and (row["role"] != "staff" or row["parent_id"] != int(actor_uid)):
            raise PermissionError("代理账户仅可删除自己名下的子账户。")
        if row["role"] == "admin":
            other_admins = c.execute(
                "SELECT COUNT(*) FROM users WHERE role='admin' AND enabled=1 AND id<>?", (uid,)
            ).fetchone()[0]
            if not other_admins:
                raise ValueError("不能删除最后一个启用的总账户。")
        if row["role"] == "agent":
            has_stores = c.execute(
                "SELECT 1 FROM stores WHERE owner_agent_id=? AND removed_at IS NULL LIMIT 1", (uid,)
            ).fetchone()
            if has_stores:
                raise ValueError("该代理名下仍有活跃店铺，请先移除店铺或改用停用功能。")
            c.execute("DELETE FROM users WHERE parent_id=?", (uid,))
            c.execute("DELETE FROM agent_settings WHERE agent_id=?", (uid,))
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='procurement_accounts'").fetchone():
                c.execute("DELETE FROM procurement_accounts WHERE owner=?", (uid,))
        c.execute("DELETE FROM users WHERE id=?", (uid,))
    shared.event("删除工作台账号", row["username"])
    return {"ok": True}


def _parent_enabled(c, row):
    pid = row["parent_id"] if "parent_id" in row.keys() else None
    if row["role"] == "staff" and pid is not None:
        return bool(c.execute("SELECT 1 FROM users WHERE id=? AND role='agent' AND enabled=1", (pid,)).fetchone())
    return True


def authenticate(username, password):
    uname = str(username or "").strip()
    if not uname or not password:
        raise ValueError("请输入用户名和密码。")
    with closing(shared.db()) as c:
        row = c.execute("SELECT * FROM users WHERE lower(username)=lower(?)", (uname,)).fetchone()
        if not row or not row["enabled"] or not _parent_enabled(c, row) or not _verify_password(password, row["password_hash"]):
            raise PermissionError("用户名、密码错误，或账号已停用。")
        token = secrets.token_urlsafe(36)
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        now = int(time.time())
        with c:
            c.execute("DELETE FROM user_sessions WHERE expires<=?", (now,))
            c.execute(
                "INSERT INTO user_sessions(digest,user_id,expires,created) VALUES(?,?,?,?)",
                (digest, row["id"], now + SESSION_TTL, now),
            )
    return token, _public_user(row)


def logout(token):
    if not token:
        return
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    with closing(shared.db()) as c, c:
        c.execute("DELETE FROM user_sessions WHERE digest=?", (digest,))


def session_user(token):
    if not token:
        return None
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    now = int(time.time())
    with closing(shared.db()) as c, c:
        row = c.execute(
            """SELECT u.* FROM user_sessions s JOIN users u ON u.id=s.user_id
               WHERE s.digest=? AND s.expires>? AND u.enabled=1""",
            (digest, now),
        ).fetchone()
        if not row or not _parent_enabled(c, row):
            return None
        if now + SESSION_TTL - row["updated"] > 3600:
            c.execute("UPDATE user_sessions SET expires=? WHERE digest=?", (now + SESSION_TTL, digest))
    return _public_user(row)


def change_own_password(user_id, old_password, new_password):
    with closing(shared.db()) as c, c:
        row = c.execute("SELECT * FROM users WHERE id=? AND enabled=1", (int(user_id),)).fetchone()
        if not row or not _verify_password(old_password, row["password_hash"]):
            raise PermissionError("原密码不正确。")
        pw_hash = _hash_password(new_password)
        c.execute("UPDATE users SET password_hash=?,updated=? WHERE id=?", (pw_hash, int(time.time()), int(user_id)))
    return {"ok": True}


def create_arbitration_token(user, label=""):
    if not user or user.get("id") is None:
        raise ValueError("请先初始化总账户并登录后再生成插件连接令牌。")
    token = "wba_" + secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    now = int(time.time())
    with closing(shared.db()) as c, c:
        c.execute(
            "INSERT INTO arbitration_tokens(digest,user_id,label,created) VALUES(?,?,?,?)",
            (digest, int(user["id"]), str(label or "")[:80], now),
        )
    return {"token": token, "created": now}


def list_arbitration_tokens(user_id):
    with closing(shared.db()) as c:
        rows = c.execute(
            "SELECT substr(digest,1,12) AS prefix,label,created,last_used FROM arbitration_tokens WHERE user_id=? ORDER BY created DESC",
            (int(user_id),),
        ).fetchall()
    return [dict(r) for r in rows]


def revoke_arbitration_tokens(user_id):
    with closing(shared.db()) as c, c:
        c.execute("DELETE FROM arbitration_tokens WHERE user_id=?", (int(user_id),))
    return {"ok": True}


def arbitration_user(token):
    if not token:
        return None
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    now = int(time.time())
    with closing(shared.db()) as c, c:
        row = c.execute(
            """SELECT u.* FROM arbitration_tokens t JOIN users u ON u.id=t.user_id
               WHERE t.digest=? AND u.enabled=1""",
            (digest,),
        ).fetchone()
        if not row or not _parent_enabled(c, row):
            return None
        c.execute("UPDATE arbitration_tokens SET last_used=? WHERE digest=?", (now, digest))
    return _public_user(row)


def local_bootstrap_admin():
    """Synthetic full-access admin before any account has been initialized."""
    return {
        "id": None,
        "username": "local-admin",
        "displayName": "本机管理员（未设密码）",
        "role": "admin",
        "parentId": None,
        "tenantId": None,
        "permissions": list(FEATURE_KEYS),
        "storeScope": "all",
        "allowedStores": [],
        "enabled": True,
        "bootstrap": True,
    }


def has_feature(user, feature):
    if not user:
        return False
    if user.get("role") in ("admin", "agent"):
        return True
    return feature in (user.get("permissions") or ())


def require_feature(user, *features):
    if not user:
        raise PermissionError("请先登录工作台。")
    if user.get("role") in ("admin", "agent"):
        return
    if not any(has_feature(user, f) for f in features):
        raise PermissionError("当前账号没有该功能的操作权限。")


def can_access_store(user, store_id):
    if not user or not store_id:
        return False
    if user.get("role") == "admin":
        return True
    tid = tenant_id(user)
    with closing(shared.db()) as c:
        row = c.execute(
            "SELECT owner_agent_id FROM stores WHERE id=? AND removed_at IS NULL", (str(store_id),)
        ).fetchone()
    if not row or row["owner_agent_id"] != tid:
        return False
    if user.get("role") == "agent" or user.get("storeScope") == "all":
        return True
    return str(store_id) in set(user.get("allowedStores") or ())


def visible_stores(user, all_stores):
    if not user:
        return []
    if user.get("role") == "admin":
        return list(all_stores)
    tid = tenant_id(user)
    scoped = [s for s in all_stores if s.get("owner_agent_id") == tid]
    if user.get("role") == "agent" or user.get("storeScope") == "all":
        return scoped
    allowed = set(user.get("allowedStores") or ())
    return [s for s in scoped if str(s["id"]) in allowed]


def filter_store_ids(user, requested_sid, all_stores=None):
    """Return allowed store_ids for the user, or raise PermissionError if requesting an unauthorized store."""
    if all_stores is None:
        all_stores = shared.stores()
    allowed = visible_stores(user, all_stores)
    allowed_ids = [s["id"] for s in allowed]
    if isinstance(requested_sid, (list, tuple, set)):
        wanted = [str(x).strip() for x in requested_sid if str(x).strip()]
        if wanted:
            bad = [x for x in wanted if x not in allowed_ids]
            if bad:
                raise PermissionError("当前账号无权操作该店铺。")
            return list(dict.fromkeys(wanted))
    elif requested_sid:
        if requested_sid not in allowed_ids:
            raise PermissionError("当前账号无权操作该店铺。")
        return [requested_sid]
    return [s["id"] for s in allowed if not s["sandbox"]]
