"""Local storage, protected credentials and the China-region WB transport."""

import base64
import contextvars
import ctypes
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from math import ceil
from pathlib import Path


ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get("WB_WORKBENCH_DATA", str(ROOT / ".workbench-data")))
DEFAULT_FEISHU = os.environ.get("WB_DEFAULT_FEISHU_URL", "").strip()
DEFAULT_CONFIG = {
    "threshold": "25",
    "feishu_url": DEFAULT_FEISHU,
    "feishu_sheet_id": "",
    "feishu_old_url": "",
    "feishu_old_sheet_id": "",
    "feishu_monthly": "0",
    "feishu_old_since": "",
    "daily_time": "09:00",
    "cost_interval": "30",
    "schedule_enabled": "0",
    "cost_daily_time": "22:00",
    "cost_schedule_enabled": "0",
}
STORE_GROUPS = ("new", "old")
TOKEN_RE = re.compile(r"eyJ[A-Za-z0-9_-]*\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
CATEGORIES = {"content": 1, "analytics": 2, "prices": 3, "marketplace": 4, "feedback": 7, "finance": 13}


class WBError(ValueError):
    def __init__(self, message, status=0, retry_after=0, business=False, wb_errors=()):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after
        self.business = business
        self.wb_errors = wb_errors


def db():
    DATA.mkdir(exist_ok=True, parents=True)
    con = sqlite3.connect(str(DATA / "workbench.sqlite3"), timeout=20)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA busy_timeout=20000")
    return con


def init():
    with closing(db()) as c, c:
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript(
            """
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS agent_settings(
          agent_id INTEGER NOT NULL,
          key TEXT NOT NULL,
          value TEXT NOT NULL,
          PRIMARY KEY(agent_id, key)
        );
        CREATE TABLE IF NOT EXISTS stores(id TEXT PRIMARY KEY, name TEXT NOT NULL,
          credential BLOB NOT NULL, sandbox INTEGER NOT NULL, readonly INTEGER NOT NULL,
          scopes INTEGER NOT NULL, expires INTEGER NOT NULL, created INTEGER NOT NULL,
          checked INTEGER, client_id TEXT UNIQUE, removed_at INTEGER,
          connection_version INTEGER NOT NULL DEFAULT 1, owner_agent_id INTEGER);
        CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, at INTEGER NOT NULL,
          store_id TEXT, level TEXT NOT NULL, action TEXT NOT NULL, detail TEXT NOT NULL,
          user_id INTEGER, actor_name TEXT NOT NULL DEFAULT '',
          actor_role TEXT NOT NULL DEFAULT '', agent_id INTEGER);
        """
        )
        columns = {row["name"] for row in c.execute("PRAGMA table_info(stores)")}
        if "removed_at" not in columns:
            c.execute("ALTER TABLE stores ADD COLUMN removed_at INTEGER")
        if "connection_version" not in columns:
            c.execute("ALTER TABLE stores ADD COLUMN connection_version INTEGER NOT NULL DEFAULT 1")
        if "store_group" not in columns:
            c.execute("ALTER TABLE stores ADD COLUMN store_group TEXT NOT NULL DEFAULT 'new'")
        if "owner_agent_id" not in columns:
            c.execute("ALTER TABLE stores ADD COLUMN owner_agent_id INTEGER")
        ev_cols = {row["name"] for row in c.execute("PRAGMA table_info(events)")}
        for col_name, definition in (
            ("user_id", "INTEGER"),
            ("actor_name", "TEXT NOT NULL DEFAULT ''"),
            ("actor_role", "TEXT NOT NULL DEFAULT ''"),
            ("agent_id", "INTEGER"),
        ):
            if col_name not in ev_cols:
                c.execute(f"ALTER TABLE events ADD COLUMN {col_name} {definition}")
        c.execute("CREATE INDEX IF NOT EXISTS events_actor_idx ON events(user_id,agent_id,id)")
        c.executescript("""
            CREATE TABLE IF NOT EXISTS catalog_work_units (
              id INTEGER PRIMARY KEY, at INTEGER NOT NULL, agent_id INTEGER, user_id INTEGER NOT NULL,
              actor_name TEXT NOT NULL, actor_role TEXT NOT NULL, store_id TEXT NOT NULL,
              store_name TEXT NOT NULL, kind TEXT NOT NULL, receipt TEXT NOT NULL,
              qty INTEGER NOT NULL CHECK(qty>0), UNIQUE(store_id,kind,receipt));
            CREATE INDEX IF NOT EXISTS catalog_work_actor_time ON catalog_work_units(agent_id,at,user_id);
            CREATE INDEX IF NOT EXISTS catalog_work_time ON catalog_work_units(at,id);
            CREATE TABLE IF NOT EXISTS catalog_work_price_tasks (
              store_id TEXT NOT NULL, task_id INTEGER NOT NULL, expected INTEGER NOT NULL,
              at INTEGER NOT NULL, agent_id INTEGER, user_id INTEGER NOT NULL, actor_name TEXT NOT NULL,
              store_name TEXT NOT NULL, due INTEGER NOT NULL, historical INTEGER NOT NULL DEFAULT 0,
              PRIMARY KEY(store_id,task_id));
            CREATE INDEX IF NOT EXISTS catalog_work_price_due ON catalog_work_price_tasks(due);
            CREATE INDEX IF NOT EXISTS catalog_work_price_scope ON catalog_work_price_tasks(agent_id,at);
            CREATE INDEX IF NOT EXISTS catalog_work_price_time ON catalog_work_price_tasks(at);
            CREATE TABLE IF NOT EXISTS catalog_work_trash_pending (
              store_id TEXT NOT NULL, nm INTEGER NOT NULL, operation TEXT NOT NULL, at INTEGER NOT NULL,
              agent_id INTEGER, user_id INTEGER NOT NULL, actor_name TEXT NOT NULL, store_name TEXT NOT NULL,
              basis TEXT NOT NULL, edge REAL, due INTEGER NOT NULL, version INTEGER NOT NULL,
              PRIMARY KEY(store_id,nm,operation));
            CREATE INDEX IF NOT EXISTS catalog_work_trash_due ON catalog_work_trash_pending(due);
            CREATE INDEX IF NOT EXISTS catalog_work_trash_scope ON catalog_work_trash_pending(agent_id,at);
            CREATE INDEX IF NOT EXISTS catalog_work_trash_time ON catalog_work_trash_pending(at);
        """)
        if "historical" not in {r[1] for r in c.execute("PRAGMA table_info(catalog_work_price_tasks)")}:
            c.execute("ALTER TABLE catalog_work_price_tasks ADD COLUMN historical INTEGER NOT NULL DEFAULT 0")
        if not c.in_transaction:
            c.execute("BEGIN IMMEDIATE")
        if "version" not in {r[1] for r in c.execute("PRAGMA table_info(catalog_work_trash_pending)")}:
            c.execute("ALTER TABLE catalog_work_trash_pending ADD COLUMN version INTEGER NOT NULL DEFAULT 0")
            # Reconnecting resets checked. A strictly earlier check proves the current credentials
            # were already in place when the employee submitted the removal.
            c.execute("""UPDATE catalog_work_trash_pending AS p SET version=coalesce((
                SELECT s.connection_version FROM stores s WHERE s.id=p.store_id AND s.owner_agent_id IS p.agent_id
                AND s.sandbox=0 AND s.removed_at IS NULL AND s.created<=p.at
                AND (s.connection_version=1 OR (s.checked>0 AND s.checked<p.at))),0)""")
            c.execute("DELETE FROM catalog_work_trash_pending WHERE version=0")
        c.execute("""CREATE TRIGGER IF NOT EXISTS clear_stale_employee_trash
            AFTER UPDATE OF connection_version,owner_agent_id,sandbox,removed_at ON stores
            WHEN OLD.connection_version!=NEW.connection_version OR OLD.owner_agent_id IS NOT NEW.owner_agent_id
              OR OLD.sandbox!=NEW.sandbox OR OLD.removed_at IS NOT NEW.removed_at
            BEGIN DELETE FROM catalog_work_trash_pending WHERE store_id=OLD.id; END""")
        _import_stock_work(c)
        _import_catalog_receipts(c)


def _import_catalog_receipts(conn):
    marker = "catalog_work_receipt_history_v1"
    if conn.execute("SELECT 1 FROM settings WHERE key=?", (marker,)).fetchone():
        return
    price = re.compile(r"已向「.{1,100}」提交 ([1-9][0-9]{0,4}) 个商品的(批量调价|全店批量调价)（跳过未变更 [0-9]+ 个，任务号 ([1-9][0-9]*(?:, [1-9][0-9]*)*)）。")
    trash = re.compile(r"已将 ([1-9][0-9]{0,2}) 个商品移入回收站（已确认在回收站 ([0-9]{1,3}) 个；下架前已清零 ([0-9]{1,3}) 个商品的全仓库存）。")
    pending = {}
    seen = set()
    for row in conn.execute("""SELECT e.*,s.name,s.owner_agent_id FROM events e JOIN stores s ON s.id=e.store_id
            WHERE e.action IN ('批量调价','全店批量调价','批量下架删除商品') AND s.sandbox=0"""):
        store_name = row["name"] if row["owner_agent_id"]==row["agent_id"] else row["store_id"]
        actor = (row["at"],row["agent_id"],row["user_id"],row["actor_name"],row["store_id"],store_name)
        employee = row["actor_role"]=="staff" and row["user_id"] and row["level"]=="info"
        if row["action"]=="批量下架删除商品":
            matched = trash.fullmatch(row["detail"])
            if employee and matched:
                count, verified, live = map(int, matched.groups())
                if count<=15 and max(live,verified)==count:
                    record_catalog_work(conn,actor,"trash","event:"+str(row["id"]),min(live,verified))
            continue
        matched = price.fullmatch(row["detail"])
        # A truncated event can still establish that a task also appeared under another operation.
        suffix = row["detail"].partition("，任务号 ")[2]
        ids = [int(v) for v in re.findall(r"[0-9]{1,18}",suffix)]
        sizes = []
        if matched and matched[2]==row["action"] and employee:
            count = int(matched[1])
            sizes = [min(500,count-offset) for offset in range(0,count,500)]
        for index, tid in enumerate(ids):
            key = row["store_id"],tid
            if key in seen:
                pending.pop(key,None)
            elif len(sizes)==len(ids) and tid>0:
                pending[key] = (*actor,tid,sizes[index],int(time.time()))
            seen.add(key)
    conn.executemany("""INSERT OR IGNORE INTO catalog_work_price_tasks
        (at,agent_id,user_id,actor_name,store_id,store_name,task_id,expected,due,historical)
        VALUES(?,?,?,?,?,?,?,?,?,1)""", pending.values())
    conn.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,'1')",(marker,))


def _import_stock_work(conn):
    marker = "catalog_work_stock_history_v1"
    if conn.execute("SELECT 1 FROM settings WHERE key=?", (marker,)).fetchone():
        return
    pattern = re.compile(r"仓库「.{1,160}」已更新并核对 ([1-9][0-9]{0,3}) 个规格库存（跳过无变化 ([0-9]{1,4}) 个）。")
    rows = conn.execute("""SELECT e.*,s.name,s.owner_agent_id FROM events e JOIN stores s ON s.id=e.store_id
            WHERE e.action='批量调整库存' AND e.level='info' AND e.actor_role='staff'
              AND e.user_id>0 AND s.sandbox=0""")
    for row in rows:
        match = pattern.fullmatch(row["detail"])
        if not match or sum(map(int, match.groups()))>1000:
            continue
        store_name = row["name"] if row["owner_agent_id"]==row["agent_id"] else row["store_id"]
        snapshot = (row["at"],row["agent_id"],row["user_id"],row["actor_name"],row["store_id"],store_name)
        record_catalog_work(conn, snapshot, "stock", "event:"+str(row["id"]), int(match[1]))
    conn.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,'1')", (marker,))


def catalog_staff(store):
    """Capture the initiating employee and seller before a verified operation or delayed receipt."""
    who = current_actor() or {}
    uid = who.get("id")
    if (who.get("role") != "staff" or type(uid) is not int or uid<=0 or store.get("sandbox")
            or who.get("parentId") != store.get("owner_agent_id")):
        return None
    label = str(who.get("displayName") or who.get("username") or "")
    return (int(time.time()),who.get("parentId"),uid,label[:100],str(store["id"]),str(store["name"])[:100])


def record_catalog_work(conn, snapshot, kind, receipt, qty):
    if snapshot and qty>0:
        conn.execute("""INSERT OR IGNORE INTO catalog_work_units
            (at,agent_id,user_id,actor_name,store_id,store_name,actor_role,kind,receipt,qty)
            VALUES(?,?,?,?,?,?,'staff',?,?,?)""", (*snapshot,kind,receipt,qty))


def record_trash_work(conn, actor, nm, card):
    try:
        stamp = datetime.fromisoformat(str(card["trashedAt"]).replace("Z","+00:00"))
        if stamp.tzinfo is None:
            return
        stamp = stamp.astimezone(timezone.utc).isoformat(timespec="microseconds")
    except (KeyError,ValueError,OverflowError):
        return
    record_catalog_work(conn,actor,"trash","wb-trash:%s:%s" % (nm,stamp),1)


_current_actor_var = contextvars.ContextVar("wb_desk_actor", default=None)


def set_actor(user):
    return _current_actor_var.set(user)


def current_actor():
    return _current_actor_var.get()


@contextmanager
def actor_context(user):
    tok = _current_actor_var.set(user)
    try:
        yield
    finally:
        _current_actor_var.reset(tok)


def setting(key, default="", agent_id=None):
    with closing(db()) as c:
        if agent_id is not None:
            row = c.execute(
                "SELECT value FROM agent_settings WHERE agent_id=? AND key=?", (int(agent_id), key)
            ).fetchone()
            if row:
                return row[0]
            if key in ("feishu_url", "feishu_old_url", "feishu_auth", "feishu_sheet_id", "feishu_old_sheet_id"):
                return default
            return DEFAULT_CONFIG.get(key, default)
        row = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else DEFAULT_CONFIG.get(key, default)


def set_setting(key, value, agent_id=None):
    with closing(db()) as c, c:
        if agent_id is not None:
            c.execute(
                "INSERT OR REPLACE INTO agent_settings(agent_id,key,value) VALUES(?,?,?)",
                (int(agent_id), key, str(value)),
            )
            return
        c.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (key, str(value)))


_PORTABLE_PREFIX = b"WBDK1:"


def _master_root_key():
    env_key = os.environ.get("WB_MASTER_KEY", "").strip()
    if env_key:
        return hashlib.sha256(b"wb-desk-env|" + env_key.encode("utf-8")).digest()
    DATA.mkdir(exist_ok=True, parents=True)
    key_file = DATA / ".master.key"
    try:
        fd = os.open(str(key_file), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, base64.urlsafe_b64encode(secrets.token_bytes(32)))
        finally:
            os.close(fd)
    except FileExistsError:
        pass
    raw = key_file.read_bytes().strip()
    if not raw:
        raise RuntimeError("工作台主密钥文件为空，请检查 .workbench-data/.master.key。")
    return hashlib.sha256(b"wb-desk-file|" + raw).digest()


def _keystream(enc_key, nonce, length):
    out = bytearray()
    counter = 0
    while len(out) < length:
        out.extend(hashlib.sha256(enc_key + nonce + counter.to_bytes(8, "big")).digest())
        counter += 1
    return bytes(out[:length])


def _portable_encrypt(data):
    root = _master_root_key()
    enc_key = hmac.new(root, b"wb-desk-enc-v1", hashlib.sha256).digest()
    mac_key = hmac.new(root, b"wb-desk-mac-v1", hashlib.sha256).digest()
    nonce = secrets.token_bytes(16)
    stream = _keystream(enc_key, nonce, len(data))
    ct = bytes(a ^ b for a, b in zip(data, stream))
    tag = hmac.new(mac_key, _PORTABLE_PREFIX + nonce + ct, hashlib.sha256).digest()
    return _PORTABLE_PREFIX + nonce + ct + tag


def _portable_decrypt(blob):
    head = len(_PORTABLE_PREFIX)
    if not blob.startswith(_PORTABLE_PREFIX) or len(blob) < head + 16 + 32:
        raise RuntimeError("凭据格式不支持在当前系统解密；跨系统迁移请重新录入店铺令牌。")
    nonce = blob[head : head + 16]
    ct = blob[head + 16 : -32]
    tag = blob[-32:]
    root = _master_root_key()
    mac_key = hmac.new(root, b"wb-desk-mac-v1", hashlib.sha256).digest()
    expected = hmac.new(mac_key, _PORTABLE_PREFIX + nonce + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(expected, tag):
        raise RuntimeError("凭据解密校验失败：请检查 WB_MASTER_KEY 或 .workbench-data/.master.key。")
    enc_key = hmac.new(root, b"wb-desk-enc-v1", hashlib.sha256).digest()
    stream = _keystream(enc_key, nonce, len(ct))
    return bytes(a ^ b for a, b in zip(ct, stream))


def _is_windows():
    return os.name == "nt"


def _protect(data, decrypt=False):
    raw_bytes = bytes(data)
    if decrypt and raw_bytes.startswith(_PORTABLE_PREFIX):
        return _portable_decrypt(raw_bytes)
    if not _is_windows():
        if decrypt:
            return _portable_decrypt(raw_bytes)
        return _portable_encrypt(raw_bytes)
    from ctypes import wintypes

    class _Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]

    raw = ctypes.create_string_buffer(raw_bytes)
    src = _Blob(len(raw_bytes), ctypes.cast(raw, ctypes.POINTER(ctypes.c_ubyte)))
    out = _Blob()
    crypt = ctypes.windll.crypt32
    fn = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    if not fn(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(out)):
        raise RuntimeError("Windows 凭据保护失败：请用保存凭据时的 Windows 账户运行。")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


def protect_text(s):
    return _protect(s.encode("utf-8"))


def reveal_text(blob):
    return _protect(bytes(blob), True).decode("utf-8")


def encode_feishu(app, secret):
    if not re.fullmatch(r"cli_[A-Za-z0-9]+", app) or not secret or len(secret) < 12:
        raise ValueError("请检查飞书 App ID 和 App Secret。")
    return base64.b64encode(protect_text(json.dumps([app, secret]))).decode()


def save_feishu(app, secret, agent_id=None):
    set_setting("feishu_auth", encode_feishu(app,secret), agent_id=agent_id)


def feishu_credentials(agent_id=None):
    v = setting("feishu_auth", agent_id=agent_id)
    if not v:
        return "", ""
    return tuple(json.loads(reveal_text(base64.b64decode(v))))


def token_meta(token):
    if not TOKEN_RE.fullmatch(token):
        raise ValueError("令牌格式不正确，请使用 WB API 集成令牌。")
    try:
        d = json.loads(base64.urlsafe_b64decode(token.split(".")[1] + "==="))
        sandbox = d["t"] is True
        if not d.get("sid") or d.get("acc") not in (1, 2, 3, 4) or sandbox != (d["acc"] == 2):
            raise ValueError()
        return {
            "id": ("test-" if sandbox else "wb-") + str(d["sid"]),
            "sandbox": sandbox,
            "readonly": bool(int(d["s"]) & (1 << 30)),
            "scopes": int(d["s"]),
            "expires": int(d["exp"]),
        }
    except (ValueError, TypeError, KeyError):
        raise ValueError("无法识别这份 WB 令牌的店铺或权限。") from None


def save_store(name, token, checked=False, *, reconnect=True, store_group=None, owner_agent_id=None):
    from orders_feishu import WRITE_LOCK

    token = token.strip()
    m = token_meta(token)
    if m["expires"] <= time.time():
        raise ValueError("该 WB 令牌已过期。")
    if store_group is not None and store_group not in STORE_GROUPS:
        raise ValueError("店铺分组无效，请选择新店铺或老店铺。")
    insert_group = store_group or "new"
    agent_val = None if owner_agent_id is None else int(owner_agent_id)
    with WRITE_LOCK, closing(db()) as c, c:
        c.execute("BEGIN IMMEDIATE")
        existing = c.execute(
            "SELECT removed_at,owner_agent_id,connection_version FROM stores WHERE id=?", (m["id"],)
        ).fetchone()
        if existing and existing["removed_at"] is None and existing["owner_agent_id"] != agent_val:
            raise ValueError("该 WB 店铺已被其他主体接入，请勿重复绑定。")
        c.execute(
            """INSERT INTO stores(id,name,credential,sandbox,readonly,scopes,expires,created,checked,store_group,owner_agent_id)
        VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
        name=excluded.name,credential=excluded.credential,sandbox=excluded.sandbox,
        readonly=excluded.readonly,scopes=excluded.scopes,expires=excluded.expires,checked=excluded.checked,
        store_group=CASE WHEN ? IS NOT NULL THEN excluded.store_group ELSE stores.store_group END,
        owner_agent_id=CASE WHEN stores.removed_at IS NOT NULL THEN excluded.owner_agent_id ELSE stores.owner_agent_id END,
        removed_at=NULL,connection_version=stores.connection_version+1
        WHERE stores.removed_at IS NULL OR ?""",
            (
                m["id"],
                name.strip()[:100] or "WB 店铺",
                protect_text(token),
                int(m["sandbox"]),
                int(m["readonly"]),
                m["scopes"],
                m["expires"],
                int(time.time()),
                int(time.time()) if checked else None,
                insert_group,
                agent_val,
                store_group,
                int(reconnect),
            ),
        )
        if (existing and checked and existing["owner_agent_id"] == agent_val
                and (existing["removed_at"] is None or reconnect)
                and not m["sandbox"] and not m["readonly"] and m["scopes"] & 26 == 26
                and c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='direct_listings'").fetchone()):
            import direct_listing
            direct_listing.renew_connection(c,m["id"],existing)
    return m["id"]


def set_store_group(store_id, group):
    from orders_feishu import WRITE_LOCK

    if group not in STORE_GROUPS:
        raise ValueError("店铺分组无效，请选择新店铺或老店铺。")
    with WRITE_LOCK, closing(db()) as c, c:
        changed = c.execute(
            "UPDATE stores SET store_group=? WHERE id=? AND removed_at IS NULL",
            (group, store_id),
        ).rowcount
    if not changed:
        raise ValueError("找不到该活跃店铺。")
    event("调整店铺分组", "%s -> %s" % (store_id, "老店铺" if group == "old" else "新店铺"), store_id)
    return {"ok": True, "group": group}


def stores():
    with closing(db()) as c:
        return [
            dict(r)
            for r in c.execute(
                """SELECT id,name,sandbox,readonly,scopes,expires,checked,client_id,connection_version,store_group,owner_agent_id
                   FROM stores WHERE removed_at IS NULL ORDER BY sandbox,store_group,name COLLATE NOCASE"""
            )
        ]


def store(store_id):
    with closing(db()) as c:
        row = c.execute("SELECT * FROM stores WHERE id=? AND removed_at IS NULL", (store_id,)).fetchone()
    if not row:
        raise ValueError("请先选择已接入的店铺。")
    r = dict(row)
    r["token"] = reveal_text(r.pop("credential"))
    return r


def remove_store(store_id, version=None):
    """Disconnect one local integration, retaining its business records and audit history."""
    from orders_feishu import WRITE_LOCK

    if not isinstance(store_id, str) or not store_id.strip():
        raise ValueError("请选择要删除的店铺。")
    if version is not None and (type(version) is not int or version < 1):
        raise ValueError("请刷新店铺列表并重新确认。")
    with WRITE_LOCK, closing(db()) as c, c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute(
            "SELECT name,removed_at,connection_version FROM stores WHERE id=?", (store_id,)
        ).fetchone()
        if not row:
            raise ValueError("找不到该店铺。")
        if row["removed_at"] is not None:
            return {"ok": True}
        if version is not None and version != row["connection_version"]:
            raise ValueError("店铺接入信息已更新，请刷新列表后重新确认删除。")
        now = int(time.time())
        c.execute(
            """UPDATE stores SET removed_at=?,connection_version=connection_version+1,
               credential=X'',client_id=NULL,checked=NULL,scopes=0,expires=0,readonly=1 WHERE id=?""",
            (now, store_id),
        )
        c.execute("DELETE FROM extension_sessions WHERE store_id=?", (store_id,))
        c.execute(
            "UPDATE discount_rules SET enabled=0,lease='',lease_until=0,retry_at=0 WHERE store_id=?",
            (store_id,),
        )
        c.execute(
            "UPDATE customer_settings SET enabled=0,revision=revision+1,next_at=0 WHERE store_id=?",
            (store_id,),
        )
        c.execute(
            """UPDATE listings SET stage='待复核',detail='店铺接入已删除，请核对原提交结果。',updated=?
               WHERE store_id=? AND stage IN ('提交中','准备提交折扣')""",
            (now, store_id),
        )
        c.execute(
            "INSERT INTO events(at,store_id,level,action,detail) VALUES(?,?,'info','删除店铺接入',?)",
            (now, store_id, row["name"]),
        )
    return {"ok": True}


def short_error(exc):
    return TOKEN_RE.sub("[已隐藏]", str(exc))[:500]


def event(action, detail="", store_id=None, level="info", actor=None):
    who = actor or current_actor() or {}
    uid = who.get("id")
    role = str(who.get("role") or ("system" if not who else ""))
    if who:
        disp = str(who.get("displayName") or who.get("username") or "").strip()
        uname = str(who.get("username") or "").strip()
        aname = f"{disp} (@{uname})" if (disp and uname and disp != uname) else (disp or uname)
        aid = uid if role == "agent" else who.get("parentId")
    else:
        aname = ""
        aid = None
    with closing(db()) as c, c:
        c.execute(
            """INSERT INTO events(at,store_id,level,action,detail,user_id,actor_name,actor_role,agent_id)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                int(time.time()),
                store_id,
                level,
                action,
                short_error(detail),
                uid,
                aname[:100],
                role[:20],
                aid,
            ),
        )


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def wb(store, area, path, method="GET", body=None):
    hosts = {
        "content": "content-api",
        "prices": "discounts-prices-api",
        "calendar": "dp-calendar-api",
        "marketplace": "marketplace-api",
        "feedback": "feedbacks-api",
        "analytics": "seller-analytics-api",
        "finance": "finance-api",
        "common": "common-api",
    }
    if not path.startswith("/") or path.startswith("//") or area not in hosts:
        raise ValueError("未知 WB 接口。")
    if store["sandbox"] and area in ("analytics", "common", "calendar", "finance"):
        raise WBError("WB 沙盒未提供该类报表、财务、通用或促销日历接口。")
    # Adding a token verifies it before it has a saved connection. All saved snapshots
    # carry a version so a queued worker cannot reuse credentials after removal or replacement.
    if "connection_version" in store:
        with closing(db()) as c:
            active = c.execute(
                "SELECT 1 FROM stores WHERE id=? AND removed_at IS NULL AND connection_version=?",
                (store["id"], store["connection_version"]),
            ).fetchone()
        if not active:
            raise WBError("该店铺接入已删除或已更新，请重新选择店铺。")
    host = hosts[area] + ("-sandbox" if store["sandbox"] else "") + ".wildberries.cn"
    headers = {"Authorization": store["token"], "Accept": "application/json", "User-Agent": "WB-Desk/1"}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request("https://" + host + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.build_opener(NoRedirect()).open(req, timeout=18) as res:
            raw = res.read(32 * 1024 * 1024)
        d = json.loads(raw) if raw else {}
        if isinstance(d, dict) and d.get("error") is True:
            raise WBError(str(d.get("errorText") or d.get("message") or "WB 返回业务错误。"), business=True)
        return d
    except urllib.error.HTTPError as ex:
        stock_errors = []
        try:
            err = json.loads(ex.read(131072 if area == "marketplace" and method == "PUT" else 8192))
            detail = ""
            if isinstance(err, dict):
                detail = err.get("detail") or err.get("errorText") or err.get("message") or err.get("title") or ""
            if method == "PUT" and area == "marketplace" and re.fullmatch(r"/api/v3/stocks/[0-9]+", path):
                entries = err if isinstance(err, list) else [err]
                for entry in entries:
                    if not isinstance(entry, dict):
                        stock_errors.clear()
                        break
                    data = entry.get("data")
                    ids = ()
                    if isinstance(data, list) and 0 < len(data) <= 1000 and all(
                        isinstance(v, dict) and type(v.get("chrtId")) is int and v["chrtId"] > 0 for v in data
                    ):
                        ids = tuple(v["chrtId"] for v in data)
                    code = str(entry.get("code") or "")[:100]
                    message = short_error(entry.get("message") or "")[:240]
                    stock_errors.append({"code":code, "message":message, "chrtIds":ids})
                if not detail:
                    detail = " / ".join(x["code"]+" "+x["message"] for x in stock_errors)
        except (ValueError, TypeError):
            detail = ""
        delays = [0]
        for header in ("X-Ratelimit-Retry", "Retry-After"):
            value = str(ex.headers.get(header) or "").strip()
            if value.isascii() and value.isdigit():
                delays.append(int(value))
            elif value and header == "Retry-After":
                try:
                    delays.append(ceil(parsedate_to_datetime(value).timestamp() - time.time()))
                except (TypeError, ValueError, OverflowError):
                    pass
        raise WBError(
            "WB %s · HTTP %s %s" % (area, ex.code, short_error(detail)),
            ex.code,
            max(delays),
            wb_errors=tuple(stock_errors),
        ) from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise WBError("连接 WB 超时或网络不可用，请稍后重试。") from None


def check_store(s):
    if s["sandbox"]:
        wb(s, "content", "/ping")
        return "WB 测试沙盒"
    response = wb(s, "common", "/api/v1/seller-info")
    region = str(response.get("country") or "").strip().upper()
    if region and region not in ("CN", "HK"):
        reported = "（{}）".format(region) if re.fullmatch(r"[A-Z]{2,3}", region) else ""
        raise ValueError("WB 返回的店铺注册地区{}暂不支持。工作台支持中国内地和中国香港的跨境店铺。".format(reported))
    return response.get("tradeMark") or response.get("name") or "WB 店铺"


def read_credential_file(path):
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "utf-16", "gb18030"):
        try:
            s = raw.decode(enc)
            if "\0" not in s:
                return s
        except UnicodeError:
            pass
    raise ValueError("凭据文件编码无法识别。")


def _xlsx_pairs(path):
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    with zipfile.ZipFile(path) as f:
        strings = []
        if "xl/sharedStrings.xml" in f.namelist():
            strings = [
                "".join(t.text or "" for t in n.iter(ns + "t"))
                for n in ET.fromstring(f.read("xl/sharedStrings.xml"))
            ]
        for row in ET.fromstring(f.read("xl/worksheets/sheet1.xml")).iter(ns + "row"):
            values = {}
            for cell in row.findall(ns + "c"):
                pos = re.sub(r"\d+", "", cell.get("r", ""))
                val = cell.findtext(ns + "v", "")
                if cell.get("t") == "s":
                    val = strings[int(val)] if val else ""
                if cell.get("t") == "inlineStr":
                    val = "".join(t.text or "" for t in cell.iter(ns + "t"))
                values[pos] = val.strip()
            if TOKEN_RE.fullmatch(values.get("B", "")):
                yield values.get("A", "WB 店铺"), values["B"]


def bootstrap():
    """Read only the files already identified by the owner in this workspace's setup."""
    if setting("bootstrapped") or os.environ.get("WB_WORKBENCH_NO_IMPORT"):
        return
    desktop = Path("D:/Desktop")
    pairs = []
    book = desktop / "店铺与API接口对照表.xlsx"
    if book.exists():
        pairs.extend(_xlsx_pairs(book))
    for filename, label in (("测试多店铺工作台.txt", "WB 测试店铺"), ("WB测试沙盒.txt", "WB 测试沙盒")):
        path = desktop / filename
        if path.is_file():
            matches = TOKEN_RE.findall(read_credential_file(path))
            if len(matches) == 1:
                pairs.append((label, matches[0]))
    names = {}
    for name, token in pairs:
        try:
            sid = token_meta(token)["id"]
            names.setdefault(sid, name)
            save_store(names[sid], token, reconnect=False)
        except ValueError as exc:
            event("跳过无法导入的店铺", short_error(exc), level="warning")
    fei = desktop / "飞书智能体.txt"
    if fei.is_file():
        s = read_credential_file(fei)
        aid = re.search(r"cli_[A-Za-z0-9]+", s)
        sec = re.search(r"(?i)app\s*secret\s*[：:=\s]+([A-Za-z0-9_.-]+)", s)
        if aid and sec:
            save_feishu(aid.group(), sec.group(1))
    set_setting("bootstrapped", "1")
    event("载入本机配置", "已接入 %d 个店铺及沙盒账户" % len(stores()))
