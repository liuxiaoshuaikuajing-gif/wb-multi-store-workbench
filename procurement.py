"""Tenant-scoped 1688 purchasing. Only an authenticated confirmation can create or pay."""
import hashlib
import json
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit

import auth
import aop1688
import catalog_cache
from aop1688 import MinimumOrderError, AopError, ORDER_FLOWS
import orders_sync
import shared


SCHEMA = """
CREATE TABLE IF NOT EXISTS procurement_accounts(
 owner INTEGER PRIMARY KEY, credential BLOB NOT NULL, fingerprint TEXT NOT NULL UNIQUE,
 addresses BLOB NOT NULL, address_id TEXT NOT NULL, signed INTEGER NOT NULL, version TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS procurement_templates(
 owner INTEGER NOT NULL, store_id TEXT NOT NULL, nm_id TEXT NOT NULL, chrt_id TEXT NOT NULL,
 item TEXT NOT NULL, PRIMARY KEY(owner,store_id,nm_id,chrt_id));
CREATE TABLE IF NOT EXISTS catalog_purchase_defaults(
 owner INTEGER NOT NULL, store_id TEXT NOT NULL, nm_id TEXT NOT NULL, chrt_id TEXT NOT NULL,
 url TEXT NOT NULL, spec TEXT NOT NULL, revision TEXT NOT NULL, cost TEXT NOT NULL DEFAULT '',
 PRIMARY KEY(owner,store_id,nm_id,chrt_id));
CREATE TABLE IF NOT EXISTS catalog_order_costs(
 store_id TEXT NOT NULL, order_id TEXT NOT NULL, owner INTEGER NOT NULL,
 nm_id TEXT NOT NULL, chrt_id TEXT NOT NULL, cost TEXT NOT NULL,
 PRIMARY KEY(store_id,order_id,owner));
CREATE TABLE IF NOT EXISTS procurement_orders(
 store_id TEXT NOT NULL, order_id TEXT NOT NULL, owner INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'draft',
 url TEXT NOT NULL DEFAULT '', spec TEXT NOT NULL DEFAULT '', spec_id TEXT NOT NULL DEFAULT '',
 quantity INTEGER NOT NULL DEFAULT 1, spec_lines TEXT NOT NULL DEFAULT '[]',
 buy_mode TEXT NOT NULL DEFAULT 'auto', order_flow TEXT NOT NULL DEFAULT '',
 note TEXT NOT NULL DEFAULT '', title TEXT NOT NULL DEFAULT '',
 image TEXT NOT NULL DEFAULT '', remember INTEGER NOT NULL DEFAULT 0, number TEXT NOT NULL DEFAULT '',
 goods TEXT NOT NULL DEFAULT '', freight TEXT NOT NULL DEFAULT '', total TEXT NOT NULL DEFAULT '',
 tracking TEXT NOT NULL DEFAULT '[]', error TEXT NOT NULL DEFAULT '', updated INTEGER NOT NULL,
 sheet_dirty INTEGER NOT NULL DEFAULT 1, revision INTEGER NOT NULL DEFAULT 1,
 quote_id TEXT NOT NULL DEFAULT '', quote BLOB, destination BLOB, buyer_id INTEGER, binding TEXT NOT NULL DEFAULT '',
 lease TEXT NOT NULL DEFAULT '', due INTEGER NOT NULL DEFAULT 0, pay_at INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(store_id,order_id));
CREATE UNIQUE INDEX IF NOT EXISTS procurement_unique_number ON procurement_orders(number) WHERE number<>'';
CREATE INDEX IF NOT EXISTS procurement_due ON procurement_orders(due) WHERE due>0;
CREATE INDEX IF NOT EXISTS procurement_dirty ON procurement_orders(owner,store_id) WHERE sheet_dirty=1;
CREATE TABLE IF NOT EXISTS procurement_refunds(
 number TEXT PRIMARY KEY, owner INTEGER NOT NULL, store_id TEXT NOT NULL, order_id TEXT NOT NULL,
 total TEXT NOT NULL, snapshot TEXT NOT NULL, archived_by INTEGER NOT NULL, archived_at INTEGER NOT NULL,
 kind TEXT NOT NULL DEFAULT 'refunded');
CREATE INDEX IF NOT EXISTS procurement_refund_order ON procurement_refunds(owner,store_id,order_id);
"""
PAID = ("paid", "shipped", "finished")
TERMINAL = ("closed", "refunded", "finished")
FILTERS = {
    "1688 待付款": ("unpaid",),
    "1688 待核实": ("creating", "paying", "unknown"),
    "1688 已付款待发货": ("paid",),
    "1688 已发货": ("shipped",),
    "1688 已完成": ("finished",),
    "1688 已退款或关闭": ("refunded", "closed"),
}
FIELDS = ("url", "spec", "spec_id", "quantity", "title", "image", "remember", "spec_lines", "buy_mode")
BUY_MODES = ("auto",) + ORDER_FLOWS
_database = orders_sync.database


def init_db():
    with _database() as c:
        c.executescript(SCHEMA + aop1688.SCHEMA)
        c.execute("PRAGMA secure_delete=ON")
        c.execute("BEGIN IMMEDIATE")
        _migrate_official_accounts(c)
        if "cost" not in {r[1] for r in c.execute("PRAGMA table_info(catalog_purchase_defaults)")}:
            c.execute("ALTER TABLE catalog_purchase_defaults ADD COLUMN cost TEXT NOT NULL DEFAULT ''")
        cols = {col[1] for col in c.execute("PRAGMA table_info(procurement_orders)")}
        if "spec_lines" not in cols:
            c.execute("ALTER TABLE procurement_orders ADD COLUMN spec_lines TEXT NOT NULL DEFAULT '[]'")
        if "buy_mode" not in cols:
            c.execute("ALTER TABLE procurement_orders ADD COLUMN buy_mode TEXT NOT NULL DEFAULT 'auto'")
        if "order_flow" not in cols:
            c.execute("ALTER TABLE procurement_orders ADD COLUMN order_flow TEXT NOT NULL DEFAULT ''")
        # Historical receipt numbers share a single uniqueness constraint for refunds and unpaid closures.
        if "kind" not in {col[1] for col in c.execute("PRAGMA table_info(procurement_refunds)")}:
            c.execute("ALTER TABLE procurement_refunds ADD COLUMN kind TEXT NOT NULL DEFAULT 'refunded'")


@contextmanager
def _write():
    with _database() as c:
        c.execute("BEGIN IMMEDIATE")
        yield c


def _now():
    return int(time.time())


def _seal(value):
    return shared.protect_text(json.dumps(value, ensure_ascii=False))


def _read(blob):
    try:
        return json.loads(shared.reveal_text(blob))
    except Exception:
        raise ValueError("无法读取本机加密的 1688 资料，请联系账户管理员。") from None


def _migrate_official_accounts(c):
    """Remove retired credentials and re-key existing receipts atomically on first upgrade."""
    mixed_schema = any(col[1]=="vendor" for col in c.execute("PRAGMA table_info(procurement_aop_accounts)"))
    if not mixed_schema and not c.execute("""SELECT 1 FROM procurement_accounts p
            LEFT JOIN procurement_aop_accounts a USING(owner) WHERE a.owner IS NULL LIMIT 1""").fetchone():
        return
    for account in c.execute("SELECT owner,credential,fingerprint FROM procurement_accounts").fetchall():
        owner,blob,old_id=account
        cfg=c.execute("SELECT app_key,token_hash,source FROM procurement_aop_accounts WHERE owner=?",(owner,)).fetchone()
        if not cfg:
            # No official authorization. Unlink the old account, never reassign its orders to a different buyer.
            c.execute("DELETE FROM procurement_accounts WHERE owner=?",(owner,))
            c.execute("""UPDATE procurement_orders SET quote=NULL,quote_id='',
                         binding=CASE WHEN binding=? THEN ? ELSE binding END WHERE owner=?""",
                      (old_id,"retired-"+secrets.token_hex(24),owner))
            continue
        credentials=_read(blob)
        auth_data=credentials.get("official") if isinstance(credentials,dict) else None
        if (not isinstance(auth_data,list) or len(auth_data)!=3 or not all(isinstance(v,str) and v for v in auth_data)
                or owner!=credentials.get("owner") or auth_data[0]!=cfg["app_key"]
                or hashlib.sha256(auth_data[2].encode()).hexdigest()!=cfg["token_hash"]):
            raise ValueError("1688 官方授权记录校验未通过，已停止迁移。")
        source=cfg["source"] if cfg["source"] in ("simple","cross") else "simple"
        clean=dict(official=auth_data,owner=owner,source=source)
        new_id="aop-"+cfg["token_hash"]
        sealed=_seal(clean)
        if _read(sealed)!=clean:
            raise ValueError("1688 官方凭据保存验证失败。")
        c.execute("UPDATE procurement_accounts SET credential=?,fingerprint=? WHERE owner=?",(sealed,new_id,owner))
        c.execute("UPDATE procurement_orders SET binding=? WHERE owner=? AND binding=?",(new_id,owner,old_id))
        if source!=cfg["source"]:
            c.execute("UPDATE procurement_aop_accounts SET source=? WHERE owner=?",(source,owner))
            c.execute("UPDATE procurement_accounts SET version=? WHERE owner=?",(secrets.token_hex(16),owner))
            c.execute("UPDATE procurement_orders SET quote=NULL,quote_id='' WHERE owner=? AND quote IS NOT NULL",(owner,))
    if mixed_schema:
        c.execute("ALTER TABLE procurement_aop_accounts DROP COLUMN vendor")
        c.execute("DELETE FROM procurement_aop_usage WHERE kind='fallback'")


def _client(credentials):
    return aop1688.Client(credentials)


def _offer(url):
    return str(aop1688.offer_id(url))


_PDD_GOODS = re.compile(r"https://mobile\.yangkeduo\.com(?::443)?/goods(?:[0-9]*|_detail)\.html"
                        r"\?[^\s\\#]+(?:#[^\s\\]*)?", re.IGNORECASE | re.ASCII)


def pdd_product_url(url):
    """Return a product destination without following links or forwarding login parameters."""
    value = re.sub(r"^拼多多\s*[:：]?\s*", "", url.strip())
    if _PDD_GOODS.fullmatch(value):
        return value
    if re.match(r"https://mobile\.yangkeduo\.com(?::443)?/login\.html\?", value, re.I | re.ASCII):
        targets = parse_qs(urlsplit(value).query, keep_blank_values=True).get("from", [])
        if len(targets) == 1 and _PDD_GOODS.fullmatch(targets[0]):
            ids = parse_qs(urlsplit(targets[0]).query, keep_blank_values=True).get("goods_id", [])
            if len(ids) == 1 and re.fullmatch(r"[1-9][0-9]{0,24}", ids[0]):
                return "https://mobile.yangkeduo.com/goods.html?goods_id=" + ids[0]
    return ""


def _owner(user):
    return auth.tenant_id(user) or 0


def _can_pay(user):
    return bool(user.get("id") and auth.has_feature(user, "orders") and auth.has_feature(user, "purchase_pay"))


def _manager(user):
    return bool(user.get("id") and user["role"] in ("admin", "agent"))


def _account(c, owner, required=True):
    row = c.execute("SELECT * FROM procurement_accounts WHERE owner=?", (owner,)).fetchone()
    if required and not row:
        raise ValueError("请先由本主体主账户绑定 1688 买家账号。")
    return dict(row) if row else {}


def _label(a):
    phone = str(a.get("mobile") or a.get("phone") or "")
    contact = "****" + phone[-4:] if phone else "未取得收货电话，请重新拉取地址"
    return "{}  {}  {}".format(a.get("fullName", ""), contact,
        "".join(str(a.get(k) or "") for k in ("provinceText","cityText","areaText","townText","address")))


def _status(user, acc):
    return dict(connected=bool(acc), canManage=_manager(user), canPay=_can_pay(user),
                signed=acc.get("signed")==1, signingIssue=acc.get("signed")==-1,
                hasDefault=bool(acc.get("address_id") and _can_pay(user)))


def order_status(c, user):
    # Do not decrypt or include credentials, contacts or address IDs in the order list.
    row = c.execute("SELECT signed,address_id FROM procurement_accounts WHERE owner=?", (_owner(user),)).fetchone()
    return _status(user, dict(row or {}))


def settings(user):
    auth.require_feature(user, "orders")
    owner = _owner(user)
    provider = {}
    with _database() as c:
        acc = _account(c,owner,False)
        cfg = c.execute("SELECT app_key,source FROM procurement_aop_accounts WHERE owner=?",(owner,)).fetchone()
        if _manager(user):
            key = cfg["app_key"] if cfg else shared.setting("aop_app_key","",agent_id=owner or None)
            provider.update(appKey=key, sourceMode=cfg["source"] if cfg else "simple",
                            todayCalls=aop1688.usage(c,owner,key) if key else {})
    visible = bool(acc and _can_pay(user))
    return dict(_status(user, acc),official=bool(cfg),**provider,
                addressId=acc["address_id"] if visible else "",
                addresses=[dict(id=a["id"], label=_label(a)) for a in _read(acc["addresses"])] if visible else [])


def _address(addresses, aid):
    matches = [a for a in addresses if aid and str(a["id"]) == str(aid)]
    if len(matches) != 1:
        raise ValueError("请选择当前 1688 账号的有效地址，地址有变化时请重新拉取。")
    return matches[0]


def _check_update(c, user, owner, old):
    manager = c.execute("SELECT * FROM users WHERE id=? AND enabled=1", (user["id"],)).fetchone()
    if not manager or manager["role"] != user["role"] or _owner(auth._public_user(manager)) != owner:
        raise PermissionError("管理权限已变更，请重新登录。")
    if _account(c, owner, False).get("version") != old.get("version"):
        raise ValueError("绑定信息已变更，请刷新后重试。")
    if c.execute("SELECT 1 FROM procurement_orders WHERE owner=? AND lease<>'' AND due>?", (owner, _now())).fetchone():
        raise ValueError("1688 正在处理该账户的订单，请稍后再更新绑定。")


def _sign_status(user, owner, old):
    try:
        signed = int(_client(_read(old["credential"])).signed() is True)
    except AopError:
        signed = -1
    with _write() as c:
        _check_update(c, user, owner, old)
        if signed != old["signed"]:
            c.execute("UPDATE procurement_accounts SET signed=?,version=? WHERE owner=?",
                      (signed, secrets.token_hex(16), owner))
            c.execute("UPDATE procurement_orders SET quote=NULL,quote_id='' WHERE owner=? AND quote IS NOT NULL", (owner,))
    shared.event("1688 采购设置", "检查免密状态 · " + {1:"已签约",0:"未就绪",-1:"未核实"}[signed])
    return settings(user)


def _official_config(b,owner):
    if b.get("confirm") is not True:
        raise ValueError("请确认使用本企业自用的 1688 买家授权。")
    app,secret,token = [str(b.get(k) or "").strip() for k in ("appKey","appSecret","accessToken")]
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}",app) or any(
            not v or len(v)>2048 or any(ch.isspace() for ch in v) for v in (secret,token)):
        raise ValueError("请完整填写官方 AppKey、AppSecret 和 AccessToken。")
    source = b.get("sourceMode","simple")
    if source not in ("simple","cross"):
        raise ValueError("请选择已开通的商品读取方式。")
    return dict(official=[app,secret,token],owner=owner,source=source)


def _same_official_buyer(old,addresses,client,owner):
    """Keep the existing buyer binding only after live read-only checks."""
    by_id={addr["id"]:_place(addr) for addr in addresses}
    stored=_read(old["addresses"])
    candidates=[a for a in stored if not old["address_id"] or a["id"]==old["address_id"]]
    if not any(a["id"] in by_id and all(_place(a)) and by_id[a["id"]]==_place(a) for a in candidates):
        raise ValueError("收货地址与原买家不符，请确认账号和默认地址。未更改授权。")
    with _database() as c:
        row=c.execute("""SELECT * FROM procurement_orders WHERE owner=? AND binding=? AND number<>''
                       AND status IN ('paid','shipped','finished') ORDER BY pay_at DESC,updated DESC LIMIT 1""",
                      (owner,old["fingerprint"])).fetchone()
    if row:
        r=dict(row)
        detail=client.detail(r["number"])
        _verify_items(r,detail)
        if detail.get("status") not in PAID or _money(detail)["total"]!=r["total"]:
            raise ValueError("未能核实原买家的采购单及金额，已保留原授权。")


def _configure(action, b, user):
    if not _manager(user):
        raise PermissionError("仅主账户或代理主账户可管理自己的 1688 绑定和地址。")
    owner = _owner(user)
    with _database() as c:
        old = _account(c, owner, False)
    if action != "connect-official" and not old:
        raise ValueError("请先绑定 1688 账号。")
    if action == "sign-status":
        return _sign_status(user, owner, old)
    if action=="connect-official":
        creds=_official_config(b,owner)
    else:
        creds=_read(old["credential"])
    if action=="source-mode":
        mode=b.get("sourceMode")
        if mode not in ("simple","cross"):
            raise ValueError("请选择有效的 1688 官方商品接口。")
        creds=dict(creds,source=mode)
    token_hash=hashlib.sha256(creds["official"][2].encode()).hexdigest()
    fp=old.get("fingerprint") or "aop-"+token_hash
    if action in ("address","source-mode"):
        addresses, signed = _read(old["addresses"]), old["signed"]
        aid = _address(addresses, b.get("addressId"))["id"] if action=="address" else old["address_id"]
    else:
        client = _client(creds)
        try:
            addresses = client.addresses()
        except AopError as exc:
            # Record only the sanitized decoder path, not the gateway reply or user inputs.
            if "返回格式未识别" in str(exc):
                shared.event("1688 地址簿格式",str(exc),level="warning")
            raise
        if not addresses:
            raise ValueError("1688 返回空地址列表。请确认该买家账号已有收货地址，再重新拉取。")
        try:
            signed = int(client.signed() is True)
        except AopError:
            if action=="connect-official":
                raise
            # A buyer may have address access before the payment API is enabled.
            signed = -1
        ids = [a["id"] for a in addresses]
        if len(ids) != len(set(ids)):
            raise ValueError("1688 返回重复的地址编号，请先在买家后台核实。")
        aid = old["address_id"] if old and old["address_id"] in ids else next(
            (a["id"] for a in addresses if a.get("isDefault")), ids[0] if len(ids) == 1 else "")
        if action=="connect-official":
            if not signed:
                raise ValueError("当前未确认可用的免密协议，未更改授权。请在同一 1688 买家账号检查签约。")
            if aid:
                aop1688._check_address(_address(addresses,aid))
            if old:
                _same_official_buyer(old,addresses,client,owner)
    with _write() as c:
        _check_update(c, user, owner, old)
        try:
            c.execute("""INSERT INTO procurement_aop_accounts(owner,token_hash,app_key,source)
                         VALUES(?,?,?,?) ON CONFLICT(owner) DO UPDATE SET token_hash=excluded.token_hash,
                         app_key=excluded.app_key,source=excluded.source""",
                      (owner,token_hash,creds["official"][0],creds["source"]))
            c.execute("""INSERT INTO procurement_accounts VALUES(?,?,?,?,?,?,?) ON CONFLICT(owner)
                      DO UPDATE SET credential=excluded.credential,fingerprint=excluded.fingerprint,
                      addresses=excluded.addresses,address_id=excluded.address_id,signed=excluded.signed,
                      version=excluded.version""",
                      (owner, _seal(creds), fp, _seal(addresses), aid, int(signed), secrets.token_hex(16)))
        except sqlite3.IntegrityError:
            raise ValueError("该授权已经绑定其他主体，请使用独立的 1688 买家授权。") from None
        c.execute("UPDATE procurement_orders SET quote=NULL,quote_id='' WHERE owner=? AND quote IS NOT NULL", (owner,))
    shared.event("1688 采购设置", {"addresses":"刷新地址和签约状态",
                               "connect-official":"已验证并启用 1688 官方接口",
                               "source-mode":"更新商品规格读取方式",
                               "address":"更新默认收货地址"}[action])
    return settings(user)


def _order(c, key, user):
    row = c.execute("""SELECT o.*,s.owner_agent_id,s.connection_version,s.sandbox FROM wb_orders o
                       JOIN stores s ON s.id=o.store_id AND s.removed_at IS NULL
                       WHERE o.store_id=? AND o.order_id=?""", key).fetchone()
    if not row or row["sandbox"] or (row["owner_agent_id"] or 0) != _owner(user):
        raise PermissionError("只能在所属主体的正式店铺中操作采购。")
    if user["role"] == "staff" and user.get("storeScope") != "all" and key[0] not in user.get("allowedStores", []):
        raise PermissionError("无权操作该店铺。")
    return dict(row)


def _row(c, key):
    return dict(c.execute("SELECT * FROM procurement_orders WHERE store_id=? AND order_id=?", key).fetchone() or {})


def _wb_canceled(o):
    return bool(orders_sync.is_canceled_status(o.get("supplier_status"), o.get("wb_status"), o.get("is_canceled")))


def _wb_reason(o):
    if _wb_canceled(o):
        return "WB 订单已取消或拒收。"
    if (o.get("wb_status") or "").lower() not in ("", "waiting") or (o.get("supplier_status") or "").lower() not in ("", "new", "confirm"):
        return "WB 订单已进入履约或结束状态。"
    return ""


def _reason(o, r):
    reason = _wb_reason(o)
    if reason:
        return reason
    if o.get("cost") not in (None,"") or o.get("cost_invalid"):
        return "已有采购成本记录，请核实，避免重复采购。"
    if o.get("sheet_purchase_number") and o["sheet_purchase_number"] != r.get("number"):
        return "飞书已有采购单号，请核实，避免重复采购。"
    return ""


def _template_key(o, owner):
    return owner, o["store_id"], o["nm_id"], o["chrt_id"]


def _catalog_access(store, user):
    return (bool(user.get("id")) and not store["sandbox"] and auth.has_feature(user, "products")
            and (store["owner_agent_id"] or 0) == _owner(user))


def _catalog_revision(c, o, owner):
    r = c.execute("""SELECT revision FROM catalog_purchase_defaults
                     WHERE owner=? AND store_id=? AND nm_id=? AND chrt_id=?
                       AND (url<>'' OR spec<>'')""", _template_key(o,owner)).fetchone()
    return r[0] if r else ""


def _catalog_sources(c, sid, user, ids):
    """Load only the visible page. Product-only staff never receive 1688 order memory."""
    marks = ",".join("?" for _ in ids)
    args = (_owner(user), sid, *ids)
    sources = {}
    for nm, cid, url, spec, revision, cost in c.execute(
            f"""SELECT nm_id,chrt_id,url,spec,revision,cost FROM catalog_purchase_defaults
                WHERE owner=? AND store_id=? AND nm_id IN ({marks})""", args):
        sources.setdefault(nm, {})[cid] = dict(url=url, spec=spec, revision=revision, cost=cost)
    can_edit_memory = auth.has_feature(user, "orders")
    for nm, cid, raw in c.execute(
            f"""SELECT nm_id,chrt_id,item FROM procurement_templates
                WHERE owner=? AND store_id=? AND nm_id IN ({marks})""", args):
        entry = sources.setdefault(nm, {}).setdefault(cid, dict(url="",spec="",revision="",cost=""))
        entry["hasMemory"] = True
        if not can_edit_memory:
            entry["locked"] = True
            continue
        item = json.loads(raw)
        entry["memory"] = dict(url=item["url"], spec=item["spec"], quantity=item["quantity"])
        entry["revision"] += "." + hashlib.sha256(raw.encode()).hexdigest()
    return sources


def attach_catalog_sources(store, user, items):
    if not items or not _catalog_access(store,user):
        return
    with _database() as c:
        c.execute("BEGIN")
        sources = _catalog_sources(c,store["id"],user,[str(item["nmId"]) for item in items])
    for item in items:
        available = sources.get(str(item["nmId"]), {})
        item["purchaseSources"] = {str(v["chrtId"]): available[str(v["chrtId"])]
                                   for v in item["variants"] if str(v["chrtId"]) in available}


def _catalog_link(raw):
    if not raw:
        return ""
    pdd = pdd_product_url(raw)
    if pdd:
        return pdd
    return "https://detail.1688.com/offer/" + _offer(raw) + ".html"


def _catalog_cost(value):
    """CNY total per FBS order, including domestic freight. Empty and zero are distinct."""
    raw = "" if value is None else str(value).strip()
    if not raw:
        return ""
    if not re.fullmatch(r"(?:[0-9]{1,12}(?:\.[0-9]{1,2})?|\.[0-9]{1,2})",raw):
        raise ValueError("采购成本请填写非负人民币金额，整数部分最多 12 位，小数最多 2 位。")
    return format(Decimal(raw),".2f")


def save_catalog_sources(store, user, body):
    """Atomically edit only requested WB variants. Never accept a supplier SKU or payment flag here."""
    if not _catalog_access(store,user):
        raise PermissionError("请在店铺所属主体的正式账户内设置采购资料。")
    owner, sid = _owner(user), store["id"]
    nm, entries = str(body.get("nmId") or ""), body.get("entries")
    if (not re.fullmatch(r"[1-9][0-9]{0,17}",nm) or not isinstance(entries,list)
            or not entries or len(entries)>1000):
        raise ValueError("请选择有效商品和需要保存的规格。")
    if body.get("connectionVersion") != store["connection_version"]:
        raise ValueError("店铺接入已变更，请刷新后重新填写。")
    with _write() as c:
        card = c.execute("""SELECT a.payload FROM catalog_cards a JOIN stores s ON a.store_id=s.id
                    WHERE a.store_id=? AND a.nm=? AND a.trash=0 AND a.observed>?
                      AND s.removed_at IS NULL AND s.sandbox=0 AND COALESCE(s.owner_agent_id,0)=?
                      AND s.connection_version=?""",
                    (sid,int(nm),_now()-catalog_cache.RETENTION,owner,store["connection_version"])).fetchone()
        if not card:
            raise ValueError("在售商品信息已变更或缓存已过期，请同步商品后重试。")
        valid = {str(v.get("chrtID") or v.get("chrtId")) for v in json.loads(card[0]).get("sizes") or []}
        previous = _catalog_sources(c,sid,user,[nm]).get(nm,{})
        seen = set()
        for entry in entries:
            if not isinstance(entry,dict) or set(entry)-{"chrtId","url","spec","cost","revision","overrideMemory"}:
                raise ValueError("采购资料只接受商品链接、手填规格和采购成本。")
            cid = str(entry.get("chrtId") or "")
            if cid in seen or cid not in valid or not re.fullmatch(r"[1-9][0-9]{0,17}",cid):
                raise ValueError("WB 规格已变更或重复，请刷新后重新填写。")
            seen.add(cid)
            old = previous.get(cid,{})
            raw, spec = entry.get("url",old.get("url","")), entry.get("spec",old.get("spec",""))
            if old.get("locked") and ("cost" not in entry or (raw,spec)!=(old["url"],old["spec"])):
                raise PermissionError("已有 1688 记忆的链接和规格仅可由有 FBS 订单权限的账号修改。")
            if entry.get("revision","") != old.get("revision",""):
                raise ValueError("采购资料已被更新，请刷新商品列表后再编辑。")
            cost = _catalog_cost(entry.get("cost",old.get("cost","")))
            if (not isinstance(raw,str) or not isinstance(spec,str) or len(raw)>1500 or len(spec)>150
                    or re.search(r"[\x00-\x1f\x7f]",raw+spec)):
                raise ValueError("采购链接最多 1500 字，规格最多 150 字，请勿输入换行或控制字符。")
            url, spec = _catalog_link(raw.strip()), spec.strip()
            key = (owner,sid,nm,cid)
            if not url and not spec and not cost:
                c.execute("""DELETE FROM catalog_purchase_defaults
                             WHERE owner=? AND store_id=? AND nm_id=? AND chrt_id=?""",key)
                continue
            if (old.get("hasMemory") and (url or spec) and (url,spec)!=(old["url"],old["spec"])
                    and entry.get("overrideMemory") is not True):
                raise ValueError("此规格已有 1688 采购记忆，请确认新订单改用手填资料。")
            c.execute("""INSERT INTO catalog_purchase_defaults(owner,store_id,nm_id,chrt_id,url,spec,revision,cost)
                         VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(owner,store_id,nm_id,chrt_id) DO UPDATE SET
                         url=excluded.url,spec=excluded.spec,revision=excluded.revision,cost=excluded.cost""",
                      key+(url,spec,secrets.token_hex(12),cost))
        current = _catalog_sources(c,sid,user,[nm]).get(nm,{})
    shared.event("商品采购资料", f"WB {nm} 已更新 {len(seen)} 个规格的采购资料",sid)
    return {"nmId":nm, "purchaseSources":{cid:v for cid,v in current.items() if cid in valid}}


def seed_catalog_drafts(c, store, new_ids):
    """Snapshot manual defaults on first WB intake only. Leave all existing orders and verified SKUs alone."""
    if not new_ids or store.get("sandbox") or not store.get("connection_version"):
        return
    for start in range(0,len(new_ids),400):
        ids = new_ids[start:start+400]
        match = """ FROM wb_orders o JOIN stores s ON s.id=o.store_id
             JOIN catalog_purchase_defaults d ON d.store_id=o.store_id AND d.owner=COALESCE(s.owner_agent_id,0)
               AND d.nm_id=o.nm_id AND d.chrt_id=o.chrt_id
             WHERE s.removed_at IS NULL AND s.sandbox=0 AND s.connection_version=? AND s.owner_agent_id IS ?
               AND o.store_id=? AND o.order_id IN (""" + ",".join("?" for _ in ids) + ")"
        args = (store["connection_version"],store.get("owner_agent_id"),store["id"],*ids)
        # A cost alone must not create a draft that shadows a verified 1688 SKU.
        c.execute("""INSERT INTO procurement_orders(store_id,order_id,owner,url,spec,updated)
             SELECT o.store_id,o.order_id,d.owner,d.url,d.spec,?""" + match + """
             AND (d.url<>'' OR d.spec<>'') ON CONFLICT(store_id,order_id) DO NOTHING""", (_now(),*args))
        # wb_orders.cost is payment evidence. Never put a catalog estimate into that field.
        c.execute("""INSERT INTO catalog_order_costs(store_id,order_id,owner,nm_id,chrt_id,cost)
             SELECT o.store_id,o.order_id,d.owner,d.nm_id,d.chrt_id,d.cost""" + match + """
             AND d.cost<>'' ON CONFLICT(store_id,order_id,owner) DO NOTHING""", args)


def _initial(c, o, owner):
    item = dict(url="",spec="",spec_id="",quantity=1,title="",image="",remember=0,spec_lines="[]",buy_mode="auto")
    if o["chrt_id"] and o["nm_id"]:
        template = c.execute("""SELECT item FROM procurement_templates WHERE owner=? AND store_id=?
                              AND nm_id=? AND chrt_id=?""", _template_key(o, owner)).fetchone()
        if template:
            item.update(json.loads(template[0]))
            return item
    if o["article"]:
        link = c.execute("SELECT purchase_url,purchase_spec FROM purchase_links WHERE store_id=? AND article=?",
                         (o["store_id"],o["article"])).fetchone()
        if link:
            item.update(url=link[0],spec=link[1])
    return item


def _lines(r):
    # Only multi-spec purchases need the new field. A single spec keeps the legacy representation.
    return json.loads(r.get("spec_lines") or "[]")


def _order_flow(r):
    # The previous version created only wholesale orders. Never reroute an existing order.
    return r.get("order_flow") or ("general" if r.get("number") else "")


def _matches_memory(c, o, owner, r):
    # A previously saved draft can still say "remember" after another order
    # has changed or removed the template for this WB SKU.
    if not (r.get("remember") and r.get("url") and (r.get("spec_id") or _lines(r)) and r.get("spec")
            and o["nm_id"] and o["chrt_id"]):
        return False
    template = _initial(c, o, owner)
    return (_lines(template) == _lines(r) and
            all(template[k] == r[k] for k in ("url", "spec_id", "spec", "quantity", "remember", "buy_mode")))


def _repurchase_reason(o, r):
    if r.get("status") != "refunded" or not r.get("number"):
        return "请先同步原采购单，确认退款状态。"
    if r.get("lease") and r["due"] > _now():
        return "正在核对原单，请稍后再试。"
    if o.get("sheet_purchase_number") and o["sheet_purchase_number"] != r["number"]:
        return "飞书有其他采购单号，请先核对。"
    if o.get("cost_invalid") or (o.get("cost") not in ("",None) and
            orders_sync.decimal_value(o["cost"]) != orders_sync.decimal_value(r["total"])):
        return "采购成本与原单不一致，请先核对。"
    return _wb_reason(o)


def _retry_reason(o, r):
    if r.get("status") != "closed" or not r.get("number"):
        return "原采购单状态已变化，请刷新后核对。"
    if r.get("lease") and r["due"] > _now():
        return "正在核对原单，请稍后再试。"
    if not r.get("destination") or not r.get("binding"):
        return "原采购单缺少买家或收货地址记录，请在 1688 核对。"
    if not r.get("url") or pdd_product_url(r["url"]) or not (r.get("spec_id") or _lines(r)):
        return "原采购单缺少有效的 1688 商品或规格，请核对原单。"
    if json.loads(r["tracking"]):
        return "原采购单已有物流，请先核对是否发货。"
    return _reason(o,r)


def _history(c, owner, key):
    return [json.loads(row[0]) for row in c.execute("""SELECT snapshot FROM procurement_refunds
            WHERE owner=? AND store_id=? AND order_id=? ORDER BY rowid DESC""", (owner,*key))]


def _sheet_conflict(c, key):
    if c.execute("""SELECT 1 FROM order_sync_issues WHERE store_id=? AND item=?
                    AND stage='1688采购回填'""", key).fetchone():
        return "采购单有飞书回填冲突，请先核对采购表。"
    return ""


def _view(c, o, user, store_owner):
    key = o["store_id"],o["order_id"]
    r = _row(c, key)
    allowed = bool(user.get("id")) and store_owner == _owner(user) and store_owner >= 0
    if r and r["owner"] != store_owner:
        allowed, r = False, {}
    status = r.get("status", "draft")
    why = _reason(o, r) if allowed else "请在店铺所属主体的正式账户内操作。"
    if not r and allowed:
        r = _initial(c, o, store_owner)
    if status in PAID or status in ("closed","refunded"):
        why = ""
    history = _history(c, store_owner, key) if allowed and r.get("revision") else []
    review = None
    if allowed and r.get("revision"):
        saved = c.execute("""SELECT summary FROM procurement_sheet_reviews
                             WHERE owner=? AND store_id=? AND order_id=?""",(store_owner,*key)).fetchone()
        if saved:
            review = json.loads(saved["summary"])
    repurchase = allowed and _can_pay(user) and status == "refunded"
    retry = allowed and _can_pay(user) and status == "closed"
    if retry:
        why = _retry_reason(o,r) or _sheet_conflict(c,key)
        if not why and not c.execute("SELECT 1 FROM procurement_accounts WHERE owner=? AND fingerprint=?",
                                     (store_owner,r["binding"])).fetchone():
            why = "请使用原采购单绑定的 1688 买家账号。"
    elif repurchase:
        why = _repurchase_reason(o,r) or _sheet_conflict(c,key)
    elif history and status in ("draft","unpaid"):
        why = why or _sheet_conflict(c,key)
    payable = allowed and not why and _can_pay(user) and status in ("draft","unpaid")
    batch = (payable and not history and not review and status == "draft" and not r.get("number") and
             not (r.get("lease") and r["due"] > _now()) and _matches_memory(c,o,store_owner,r))
    return dict(url=r.get("url",""), specId=r.get("spec_id",""), spec=r.get("spec",""), lines=_lines(r),
                catalogRevision=_catalog_revision(c,o,store_owner) if allowed and status=="draft" else "",
                buyMode=r.get("buy_mode","auto"), flow=_order_flow(r),
                quantity=r.get("quantity",1), title=r.get("title",""), image=r.get("image",""),
                note=r.get("note",""), remember=bool(r.get("remember")), status=status,
                number=r.get("number") or o.get("sheet_purchase_number") or "",
                goods=r.get("goods",""), freight=r.get("freight",""), total=r.get("total",""),
                tracking=json.loads(r.get("tracking","[]")), error=r.get("error",""),
                payAt=r.get("pay_at",0) if status in PAID + ("refunded",) else 0,
                canRepurchase=repurchase and not why, canRetryPayment=retry and not why,
                revision=r.get("revision"), history=history, sheetReview=review,
                canEdit=allowed, canPay=payable, batchReady=batch, wbCanceled=_wb_canceled(o),
                canRefresh=allowed and bool(r.get("number")), reason=why)


def attach(c, rows, user):
    if not rows:
        return
    owners = {r[0]:r[1] for r in c.execute("""SELECT id,CASE WHEN sandbox=1 OR removed_at IS NOT NULL
                                          THEN -1 ELSE COALESCE(owner_agent_id,0) END FROM stores""")}
    for o in rows:
        o["purchase"] = _view(c, o, user, owners.get(o["store_id"], -1))


def _product(client, url):
    offer = _offer(url)
    product = client.product(url)
    if str(product["offerId"]) != offer:
        raise ValueError("1688 返回商品与链接不一致。")
    return product


def _requested_lines(lines):
    if not isinstance(lines, list) or not lines:
        raise ValueError("请勾选需要采购的规格。")
    seen = set()
    for line in lines:
        if not isinstance(line, dict) or set(line) - {"specId", "spec", "quantity"}:
            raise ValueError("一笔采购只能选择同一链接下的商品规格。")
        sid, qty = line.get("specId"), line.get("quantity")
        if not isinstance(sid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", sid) or sid in seen:
            raise ValueError("商品规格无效或重复，请重新选择。")
        if type(qty) is not int or not 1 <= qty <= 9999:
            raise ValueError("每个规格的采购数量须为 1 至 9999 之间的整数。")
        seen.add(sid)
    return lines


def _selection(product, requested):
    specs = {str(s["specId"]):s for s in product["specs"]}
    if len(specs) != len(product["specs"]):
        raise ValueError("1688 返回重复规格，请重新读取。")
    selected = []
    for line in requested:
        sid, qty = line["specId"], line["quantity"]
        s = specs.get(sid)
        if not s:
            raise ValueError("1688 商品规格已变更，请重新读取并选择。")
        if s.get("stock") is not None and Decimal(str(s["stock"])) < qty:
            raise ValueError("1688 规格「{}」库存不足。".format(s["spec"]))
        selected.append(dict(specId=sid, spec=s["spec"], quantity=qty))
    first = selected[0]
    multi = len(selected) > 1
    label = "；".join("{spec} × {quantity}".format(**line) for line in selected) if multi else first["spec"]
    return dict(spec=label, spec_id="" if multi else first["specId"], quantity=sum(s["quantity"] for s in selected),
                spec_lines=json.dumps(selected, ensure_ascii=False) if multi else "[]",
                title=product.get("title",""), image=specs[first["specId"]].get("image") or product.get("image",""))


def _check_selection(client, r):
    requested = _lines(r) or [dict(specId=r["spec_id"], quantity=r["quantity"])]
    live = _selection(_product(client, r["url"]), _requested_lines(requested))
    if (_lines(live) != _lines(r) or any(live[k] != r[k] for k in ("spec_id", "spec", "quantity"))):
        raise ValueError("商品规格描述或数量有变化，请重新读取并选择。")


def _save(b, user, key):
    owner = _owner(user)
    with _database() as c:
        o = _order(c, key, user)
        old = _row(c, key)
        item = {k:old[k] for k in FIELDS} if old else _initial(c, o, owner)
    note = str(b.get("note",old.get("note","")) or "").strip()
    if len(note) > 500:
        raise ValueError("备注最多 500 字。")
    if old.get("status","draft") != "draft":
        if old["owner"] != owner:
            raise PermissionError("采购单不属于当前主体。")
        if "lines" in b and b["lines"] != _lines(old):
            raise ValueError("采购已发起，仅可修改备注。")
        for field, name in (("url","url"), ("specId","spec_id"), ("quantity","quantity"), ("spec","spec"),
                           ("buyMode","buy_mode")):
            if field in b and str(b[field]) != str(old[name]):
                raise ValueError("采购已发起，仅可修改备注。")
    elif any(k in b for k in ("url","spec","quantity","specId","remember","lines","buyMode")):
        if _lines(item) and "lines" not in b:
            raise ValueError("该订单含多个规格，请刷新页面核对完整采购明细。")
        url = str(b.get("url",item["url"]) or "").strip()
        if len(url) > 1500:
            raise ValueError("采购链接过长。")
        lines = b.get("lines", [])
        if lines != []:
            _requested_lines(lines)
            if b.get("specId") or ("quantity" in b and b["quantity"] != sum(x["quantity"] for x in lines)):
                raise ValueError("商品规格或总数量与采购明细不一致。")
        spec_id = "" if lines else str(b.get("specId",item["spec_id"] if url == item["url"] else "") or "")
        pdd = pdd_product_url(url)
        if pdd:
            if spec_id or lines:
                raise ValueError("拼多多链接仅用于跳转，请手填规格。")
            url = pdd
        elif url:
            url = "https://detail.1688.com/offer/" + _offer(url) + ".html"
        mode = b.get("buyMode", item["buy_mode"] if url == item["url"] else "auto")
        if mode not in BUY_MODES or (mode != "auto" and (pdd or not url)):
            raise ValueError("请选择 1688 商品链接和有效的下单方式。")
        item["buy_mode"] = mode
        if not lines:
            spec = str(b.get("spec",item["spec"]) or "").strip()
            count = b.get("quantity",item["quantity"])
            if (not spec_id and len(spec)>150) or not re.fullmatch(r"[1-9][0-9]{0,3}", str(count)):
                raise ValueError("请检查规格和采购数量（1–9999）。")
            if spec_id:
                lines = _requested_lines([dict(specId=spec_id, spec=spec, quantity=int(count))])
            else:
                item.update(title="", image="", spec=spec, spec_id="", spec_lines="[]", quantity=int(count))
        if lines:
            if not url:
                raise ValueError("请先选择采购商品。")
            previous = _lines(item) or [dict(specId=item["spec_id"], spec=item["spec"], quantity=item["quantity"])]
            if url != item["url"] or lines != previous:
                with _database() as c:
                    acc = _account(c, owner)
                item.update(_selection(_product(_client(_read(acc["credential"])),url), lines))
        item.update(url=url, remember=int(bool(b.get("remember",item["remember"]) and lines and o["chrt_id"] and o["nm_id"])))
    with _write() as c:
        current = _order(c, key, user)
        r = _row(c, key)
        if r and r["owner"] != owner:
            raise PermissionError("采购单不属于当前主体。")
        if r.get("revision") != old.get("revision") or (r.get("lease") and r["due"]>_now()) or _template_key(current, owner)!=_template_key(o, owner):
            raise ValueError("采购信息已变更，请刷新。")
        c.execute("""INSERT INTO procurement_orders(store_id,order_id,owner,url,spec,spec_id,quantity,title,image,remember,spec_lines,buy_mode,note,updated)
                      VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(store_id,order_id) DO UPDATE SET
                      url=excluded.url,spec=excluded.spec,spec_id=excluded.spec_id,quantity=excluded.quantity,
                      title=excluded.title,image=excluded.image,remember=excluded.remember,spec_lines=excluded.spec_lines,note=excluded.note,
                      buy_mode=excluded.buy_mode,updated=excluded.updated,sheet_dirty=1,revision=revision+1,quote=NULL,quote_id=''""",
                  (*key,owner,*(item[k] for k in FIELDS),note,_now()))
        if item["remember"] and r.get("status","draft") == "draft" and "remember" in b:
            revision = _catalog_revision(c,current,owner)
            if revision != b.get("catalogRevision",""):
                raise ValueError("商品页采购资料已变更，请刷新订单后再记忆。")
            c.execute("INSERT OR REPLACE INTO procurement_templates VALUES(?,?,?,?,?)",
                      (*_template_key(o,owner),json.dumps(item, ensure_ascii=False)))
            # A new FBS memory replaces the manual selection, not the per-order cost estimate.
            if revision:
                c.execute("""DELETE FROM catalog_purchase_defaults WHERE owner=? AND store_id=?
                          AND nm_id=? AND chrt_id=? AND cost=''""",_template_key(o,owner))
                c.execute("""UPDATE catalog_purchase_defaults SET url='',spec='',revision=?
                          WHERE owner=? AND store_id=? AND nm_id=? AND chrt_id=?""",
                          (secrets.token_hex(12),*_template_key(o,owner)))
        elif (r.get("status","draft") == "draft" and not pdd_product_url(item["url"])
              and (old.get("remember") and "url" in b or b.get("remember") is False)
              and _matches_memory(c,o,owner,old or _initial(c,o,owner))):
            c.execute("DELETE FROM procurement_templates WHERE owner=? AND store_id=? AND nm_id=? AND chrt_id=?",
                      _template_key(o,owner))
        return _view(c,current,user,owner)



def _money(data):
    result = {}
    for k in ("goods","freight","total"):
        v = orders_sync.decimal_value(data.get(k))
        if v is None or v < 0 or v != v.quantize(Decimal("0.01")):
            raise ValueError("货款、国内运费或合计不完整，已停止采购。")
        result[k] = format(v,".2f")
    if Decimal(result["total"]) <= 0 or Decimal(result["goods"]) + Decimal(result["freight"]) != Decimal(result["total"]):
        raise ValueError("1688 应付金额不符，已停止采购。")
    return result


def _place(address):
    def norm(k):
        return re.sub(r"\s+", "", str(address.get(k) or ""))
    return (norm("fullName"), norm("mobile") or norm("phone"), norm("provinceText"), norm("cityText"),
            "".join(norm(k) for k in ("areaText","townText","address")))


def _verify_items(r, detail):
    expected = _lines(r) or [dict(specId=r["spec_id"], quantity=r["quantity"])]
    receipt = detail.get("lines", [dict(specId=detail.get("specId"), quantity=detail.get("quantity"))])
    quantities = {x["specId"]:x["quantity"] for x in _requested_lines(expected)}
    if (str(detail.get("orderId")) != r["number"] or detail.get("offerId") != _offer(r["url"])
            or detail.get("specId") != r["spec_id"] or detail.get("quantity") != r["quantity"]
            or {x["specId"]:x["quantity"] for x in _requested_lines(receipt)} != quantities):
        raise ValueError("1688 订单的商品、规格或数量不符，请在买家后台核对。")


def _verify_detail(r, detail, address):
    _verify_items(r,detail)
    if not all(_place(address)) or _place(detail.get("address") or {}) != _place(address):
        raise ValueError("1688 收货信息不符或已脱敏，请在买家后台核对。")
    return _money(detail)


def _eligible(o, r, owner, *, retry=False):
    if r and pdd_product_url(r["url"]):
        raise ValueError("拼多多链接仅用于跳转，请在拼多多完成采购。")
    if not r or not (r["spec_id"] or _lines(r)) or not r["url"]:
        raise ValueError("请先保存 1688 采购链接和具体商品规格。")
    if r["owner"] != owner:
        raise PermissionError("采购单不属于当前主体。")
    if not retry and (r["status"] not in ("draft","unpaid") or (r["lease"] and r["due"] > _now())):
        raise ValueError("采购已提交，请先同步原采购单，勿重复付款。")
    reason = _retry_reason(o,r) if retry else _reason(o,r)
    if reason:
        raise ValueError(reason)


def _live_wb(key, version, owner):
    store = shared.store(key[0])
    if (store["owner_agent_id"] or 0) != owner or store["connection_version"] != version:
        raise PermissionError("WB 店铺接入信息已变更，请重新核对。")
    result = orders_sync._wb(store, "marketplace", "/api/v3/orders/status", "POST", {"orders":[int(key[1])]})
    receipts = {}
    orders_sync._collect_status_receipts(result,{key[1]},receipts)
    status = receipts.get(key[1])
    if status and status[2]:
        # Make a cancellation detected at checkout visible on the very next list read.
        with _write() as c:
            c.execute("""UPDATE wb_orders SET supplier_status=?,wb_status=?,is_canceled=1
                         WHERE store_id=? AND order_id=? AND EXISTS (
                            SELECT 1 FROM stores s WHERE s.id=wb_orders.store_id AND s.removed_at IS NULL
                            AND s.sandbox=0 AND s.connection_version=? AND COALESCE(s.owner_agent_id,0)=?)""",
                      (status[0],status[1],*key,version,owner))
        raise ValueError("WB 已确认订单取消或拒收，已停止采购和付款。")
    if not status or status[0] not in ("new","confirm") or status[1] != "waiting":
        raise ValueError("WB 未确认订单仍待履约，请同步订单后核对，已暂停采购。")


def _check_repurchase(c, key, user, b):
    owner = _owner(user)
    o = _order(c,key,user)
    r = _row(c,key)
    if r and r["owner"] != owner:
        raise PermissionError("采购单不属于当前主体。")
    reason = _repurchase_reason(o,r) or _sheet_conflict(c,key)
    if reason:
        raise ValueError(reason)
    if b.get("confirm") is not True or (b.get("number"),b.get("revision")) != (r["number"],r["revision"]):
        raise ValueError("原单已变化或尚未确认，请刷新后核对。")
    acc = _account(c,owner)
    if not r["binding"] or acc["fingerprint"] != r["binding"]:
        raise ValueError("请使用原采购单绑定的 1688 买家账号。")
    return o,r,acc


def _archive_purchase(c, key, user, old, *, duplicate_close=False):
    # No access tokens, delivery addresses or quotes belong in the visible history.
    snapshot = {k:old[k] for k in ("number","status","url","title","image","spec","quantity",
                                  "note","goods","freight","total")}
    snapshot.update(specId=old["spec_id"],lines=_lines(old),tracking=json.loads(old["tracking"]),
                    buyMode=old["buy_mode"], flow=_order_flow(old))
    if old["status"] == "closed":
        snapshot.update(payAt=0, paidAmount="0.00", duplicateClose=duplicate_close)
    elif old["status"] == "refunded":
        snapshot["payAt"] = old["pay_at"]
    else:
        raise ValueError("采购单状态不允许归档。")
    c.execute("""INSERT INTO procurement_refunds(number,owner,store_id,order_id,total,snapshot,archived_by,archived_at,kind)
                 VALUES(?,?,?,?,?,?,?,?,?)""",
              (old["number"],_owner(user),*key,old["total"],json.dumps(snapshot,ensure_ascii=False),
               user["id"],_now(),old["status"]))


def _repurchase(key, user, b):
    """Archive exactly one fully refunded purchase. Never create or pay on this path."""
    owner = _owner(user)
    with _database() as c:
        o,r,acc = _check_repurchase(c,key,user,b)
    detail = _client(_read(acc["credential"])).detail(r["number"])
    if detail.get("status") != "refunded" or detail.get("fullRefund") is not True:
        raise ValueError("1688 尚未确认原单已关闭并全额退款（含运费），请先核对原单。")
    if _verify_detail(r,detail,_read(r["destination"])) != _money(r):
        raise ValueError("1688 退款原单金额与原记录不符，请先核对。")
    _live_wb(key,o["connection_version"],owner)
    with _write() as c:
        current = _current_payer(c,user)
        order,old,account = _check_repurchase(c,key,current,b)
        if (acc["version"] != account["version"] or any(order[f] != o[f] for f in
                ("connection_version","rid","nm_id","chrt_id"))):
            raise ValueError("店铺、买家账号或商品已变更，请刷新后核对。")
        _archive_purchase(c,key,current,old)
        if _matches_memory(c,order,owner,old):
            c.execute("DELETE FROM procurement_templates WHERE owner=? AND store_id=? AND nm_id=? AND chrt_id=?",
                      _template_key(order,owner))
        c.execute("""UPDATE procurement_orders SET status='draft',number='',spec='',spec_id='',spec_lines='[]',quantity=1,
                    buy_mode='auto',order_flow='',
                    title='',image='',remember=0,goods='',freight='',total='',tracking='[]',error='',
                    quote_id='',quote=NULL,destination=NULL,buyer_id=NULL,binding='',lease='',due=0,pay_at=0,
                    revision=revision+1,sheet_dirty=1,updated=? WHERE store_id=? AND order_id=?""",(_now(),*key))
        c.execute("UPDATE wb_orders SET cost=NULL,sheet_purchase_number='' WHERE store_id=? AND order_id=?",key)
        result = _view(c,_order(c,key,current),current,owner)
    shared.event("1688 退款后重新采购","WB {} · 全额退款原单 {} 已归档，尚未下单".format(key[1],r["number"]),key[0])
    return result


def _check_replacement(c, owner, key, batch, *, retry=False):
    if retry or c.execute("SELECT 1 FROM procurement_refunds WHERE owner=? AND store_id=? AND order_id=? LIMIT 1",
                 (owner,*key)).fetchone():
        if batch and not retry:
            raise ValueError("重新采购须单独核对并确认付款。")
        conflict = _sheet_conflict(c,key)
        if conflict:
            raise ValueError(conflict)
    elif batch and _sheet_conflict(c,key):
        raise ValueError("本单有飞书采购差异，请单独核对原单。")


def _verify_closed(client, r, account):
    if not r["binding"] or account["fingerprint"] != r["binding"]:
        raise ValueError("请使用原采购单绑定的 1688 买家账号。")
    detail = client.detail(r["number"])
    if (detail.get("status") != "closed" or detail.get("closedUnpaid") is not True
            or detail.get("tracking") or detail.get("fullRefund")):
        raise ValueError("1688 未确认原单已关闭、未付款且未发货，已停止重新支付。请核对原单和扣款记录。")
    if _verify_detail(r, detail, _read(r["destination"])) != _money(r):
        raise ValueError("1688 关闭原单金额与记录不一致，请同步后核对。")
    return bool(detail.get("duplicateClose"))


def _live_amounts(client, r, address, flow):
    offer, lines = _offer(r["url"]), _lines(r)
    if lines:
        return _money(client.preview_lines(offer, lines, address, flow=flow))
    return _money(client.preview(offer, r["spec_id"], r["quantity"], address, flow=flow))


def _first_quote(client, r, address):
    """Only an initial, read-only quote may switch flows. Never increase the quantity."""
    mode = r["buy_mode"]
    if mode not in BUY_MODES:
        raise ValueError("下单方式已变更，请重新保存采购资料。")
    if mode != "saleproxy":
        try:
            return "general", _live_amounts(client, r, address, "general")
        except MinimumOrderError:
            if mode == "general":
                raise ValueError("未达到普通批发起批要求。若该规格支持代发，请选「一件代发」重新核价。") from None
    try:
        return "saleproxy", _live_amounts(client, r, address, "saleproxy")
    except MinimumOrderError:
        raise ValueError("一件代发也未满足 1688 的起订要求，请核对该规格的代发条件。") from None
    except AopError as exc:
        raise ValueError("一件代发核价失败，未下单。{}".format(exc)) from None


def _check_flow(r, quote, confirmation=None):
    # Old quotes had only one possible flow. Require positive acknowledgement of
    # dropshipping even from a browser tab opened before the upgrade.
    mode, flow = quote.get("buyMode","auto"), quote.get("flow","general")
    if (flow not in ORDER_FLOWS or mode != r["buy_mode"] or mode not in ("auto", flow)
            or (_order_flow(r) and _order_flow(r) != flow)
            or (confirmation is not None and confirmation.get("flow","general") != flow)):
        raise ValueError("下单方式与报价不一致，请刷新并重新核对。")
    return flow


def _preview(key, user, b, batch=False, *, retry=False):
    owner = _owner(user)
    # Closed orders keep their own selections and destinations, never the current SKU template.
    quick = (batch and not retry) or b.get("quick") is True
    retry_info = {}
    if retry and quick:
        raise ValueError("关闭的采购单须先核验原单，不能快速重提。")
    with _database() as c:
        o = _order(c, key, user)
        r = _row(c, key)
        template = None
        if quick and not r:
            template = _initial(c, o, owner)
            r = dict(template, owner=owner, status="draft", number="", lease="")
        _eligible(o, r, owner, retry=retry)
        _check_replacement(c,owner,key,batch,retry=retry)
        if retry and (b.get("number"),b.get("revision")) != (r["number"],r["revision"]):
            raise ValueError("原采购单已变化，请刷新后核对。")
        if (quick or "buyMode" in b) and b.get("buyMode","auto") != r["buy_mode"]:
            raise ValueError("采购下单方式已变化，请刷新后核对。")
        if batch and not retry and not _matches_memory(c,o,owner,r):
            raise ValueError("该订单未记忆采购资料或记忆已变化，请单独核对链接、规格和数量。")
        acc = _account(c, owner)
        if quick and (r["status"] != "draft" or r["number"] or not acc["address_id"] or
                      b.get("addressId") != acc["address_id"] or b.get("lines", []) != _lines(r) or
                      (b.get("url"), b.get("specId"), b.get("spec"), b.get("quantity")) !=
                      (r["url"], r["spec_id"], r["spec"], r["quantity"])):
            raise ValueError("采购资料或默认地址已变化，请刷新后重新核对。")
    client = _client(_read(acc["credential"]))
    if acc["signed"] != 1 or client.signed() is not True:
        raise ValueError("未确认可用的免密协议，请在「1688 采购设置」中检查免密状态。")
    if retry:
        duplicate = _verify_closed(client, r, acc)
        _live_wb(key, o["connection_version"], owner)
        addr = _read(r["destination"])
        if _place(_address(client.addresses(),addr["id"])) != _place(addr):
            raise ValueError("原单收货地址已变化，请核对 1688 地址簿。")
        _check_selection(client, r)
        flow = _order_flow(r)
        amounts = _live_amounts(client, r, addr, flow)
        retry_info = dict(retryOf=r["number"],retryRevision=r["revision"],duplicateClose=duplicate)
    elif r["number"]:
        flow = _order_flow(r)
        if r["binding"] != acc["fingerprint"]:
            raise ValueError("请使用创建原采购单的买家账号。")
        addr = _read(r["destination"])
        detail = client.detail(r["number"])
        amounts = _verify_detail(r, detail, addr)
        if detail["status"] != "unpaid":
            raise ValueError("原采购单不是待付款状态，请先同步。")
    else:
        addr = _address(_read(acc["addresses"]), b.get("addressId") or acc["address_id"])
        if _place(_address(client.addresses(), addr["id"])) != _place(addr):
            raise ValueError("收货地址已变化，请重新拉取地址并核对。")
        _check_selection(client, r)
        flow, amounts = _first_quote(client, r, addr)
    token = secrets.token_urlsafe(24)
    quote = dict(amounts=amounts, address=addr, expires=_now()+300, user=user["id"], batch=batch,
                 buyMode=r["buy_mode"], flow=flow,
                 version=acc["version"], storeVersion=o["connection_version"], lines=_lines(r),
                 identity=[o["nm_id"],o["chrt_id"],o["rid"]], **retry_info)
    with _write() as c:
        cur = _row(c, key)
        current = _order(c,key,user)
        if (current["connection_version"] != o["connection_version"] or
                [current["nm_id"],current["chrt_id"],current["rid"]] != quote["identity"] or
                _account(c,owner)["version"] != acc["version"]):
            raise ValueError("采购信息已更新，请重新预览。")
        if template is not None:
            # Materialize a remembered SKU only after a successful live quote.
            # A concurrent edit to this order or the shared template takes precedence.
            if cur or _initial(c, current, owner) != template:
                raise ValueError("采购资料已变化，请刷新后重新核对。")
            _eligible(current,r,owner)
            c.execute("""INSERT INTO procurement_orders(store_id,order_id,owner,url,spec,spec_id,quantity,title,image,remember,spec_lines,buy_mode,updated)
                         VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""", (*key,owner,*(template[k] for k in FIELDS),_now()))
        else:
            _eligible(current,cur,owner,retry=retry)
            if cur["revision"] != r["revision"]:
                raise ValueError("采购信息已更新，请重新预览。")
            if retry:
                _revalidate(c,key,user,quote)
        if batch and not retry and not _matches_memory(c,current,owner,r):
            raise ValueError("采购记忆已变化，请刷新后核对。")
        c.execute("UPDATE procurement_orders SET quote_id=?,quote=? WHERE store_id=? AND order_id=?",
                  (token,_seal(quote),*key))
    return dict(amounts,previewId=token, addressId=addr["id"], addressLabel=_label(addr), number=r["number"],
                buyMode=r["buy_mode"], flow=flow,
                url=r["url"], specId=r["spec_id"], lines=_lines(r),
                title=r["title"],image=r["image"],spec=r["spec"],quantity=r["quantity"],**retry_info)


def _current_payer(c, user):
    # Explicitly recheck permissions revoked during any slow provider calls.
    row = c.execute("SELECT * FROM users WHERE id=? AND enabled=1", (user["id"],)).fetchone()
    if not row or not auth._parent_enabled(c,row):
        raise PermissionError("付款权限已变更。")
    current = auth._public_user(row)
    if not _can_pay(current) or _owner(current) != _owner(user):
        raise PermissionError("付款权限已变更。")
    return current


def _revalidate(c, key, user, quote):
    current = _current_payer(c,user)
    o = _order(c,key,current)
    if (quote["user"] != user["id"] or quote["expires"] <= _now() or
            quote["version"] != _account(c,_owner(user))["version"] or
            quote["storeVersion"] != o["connection_version"] or
            quote["identity"] != [o["nm_id"],o["chrt_id"],o["rid"]]):
        raise ValueError("报价已过期，或店铺、账号、商品已变化，请重新核对。")
    r = _row(c,key)
    _check_flow(r,quote)
    if quote.get("lines", []) != _lines(r):
        raise ValueError("采购规格或数量已变化，请重新核对。")
    if quote.get("retryOf") and r["status"] == "closed" and (
            quote["retryOf"] != r["number"] or quote["retryRevision"] != r["revision"]):
        raise ValueError("原采购单已变化，请重新核价。")
    _check_replacement(c,_owner(user),key,quote.get("batch"),retry=bool(quote.get("retryOf")))
    if quote.get("batch") and not quote.get("retryOf") and not _matches_memory(c,o,_owner(user),r):
        raise ValueError("采购记忆已变化，请重新核对。")
    reason = _reason(o,r)
    if reason:
        raise ValueError(reason)


def _check_batch_retry(r, quote, item):
    if (item.get("retryOf") != r["number"] or item.get("retryRevision") != r["revision"]
            or item.get("addressId") != quote["address"]["id"] or item.get("flow") != quote["flow"]):
        raise ValueError("关闭原单、收货地址或下单方式不一致，请重新核价。")
    if quote["duplicateClose"] and item.get("confirmDuplicate") is not True:
        raise ValueError("原单标有「重复下单」，请逐笔核实没有另行采购后再勾选。")


def _confirm_batch(b, user, *, retry=False):
    """Validate the complete displayed selection atomically. No supplier writes here."""
    items = b.get("items")
    if b.get("confirm") is not True or not isinstance(items,list) or not 1 <= len(items) <= 50:
        raise ValueError("请核对并确认本页 1 至 50 笔采购。")
    if retry and b.get("notBought") is not True:
        raise ValueError("请确认所有勾选的原单均未扣款，且没有另行采购。")
    owner = _owner(user)
    batch_id = secrets.token_urlsafe(24)
    total = Decimal("0.00")
    verified = {}
    with _write() as c:
        account = _account(c,owner)
        if account["signed"] != 1 or (not retry and (
                not account["address_id"] or account["address_id"] != b.get("addressId"))):
            raise ValueError("默认地址或免密状态已变更，请重新核对。")
        for item in items:
            if not isinstance(item,dict):
                raise ValueError("采购明细不完整。")
            key = str(item.get("store") or ""), str(item.get("orderId") or "")
            if key in verified:
                raise ValueError("同一笔订单不能重复采购。")
            o = _order(c,key,user)
            r = _row(c,key)
            _eligible(o,r,owner,retry=retry)
            if ((not retry and (r["status"] != "draft" or r["number"])) or not r["quote"]
                    or r["quote_id"] != item.get("previewId")):
                raise ValueError("订单 {} 的采购信息已变化，请重新预览。".format(key[1]))
            q = _read(r["quote"])
            _check_flow(r,q,item)
            if (not q.get("batch") or q.get("batchId") or bool(q.get("retryOf")) != retry
                    or (not retry and q["address"]["id"] != b["addressId"])
                    or q["amounts"]["total"] != item.get("total")):
                raise ValueError("批量报价已确认或金额、地址不符，请重新预览。")
            if retry:
                if r["binding"] != account["fingerprint"]:
                    raise ValueError("原采购单绑定的买家账号已变更，请重新核对。")
                _check_batch_retry(r,q,item)
            _revalidate(c,key,user,q)
            total += Decimal(q["amounts"]["total"])
            verified[key] = q
        amount = format(total,".2f")
        if b.get("total") != amount:
            raise ValueError("批量采购合计与逐单金额不符，请重新核对。")
        for key,q in verified.items():
            q["batchId"] = batch_id
            c.execute("UPDATE procurement_orders SET quote=? WHERE store_id=? AND order_id=?",
                      (_seal(q),*key))
    shared.event("1688 批量重新支付确认" if retry else "1688 批量采购确认",
                 "{} 笔 · 含运费 ¥{} · 尚未付款".format(len(verified),amount))
    return dict(batchId=batch_id, count=len(verified), total=amount)


def _claim(c, key, status, lease, buyer=None, address=None):
    c.execute("""UPDATE procurement_orders SET status=?,lease=?,due=?,quote_id='',quote=NULL,
               revision=revision+1, buyer_id=COALESCE(?,buyer_id),destination=COALESCE(?,destination)
               WHERE store_id=? AND order_id=?""",
              (status,lease,_now()+300,buyer,_seal(address) if address else None,*key))


def _owned(c, key, lease):
    r = _row(c,key)
    if not r or r["lease"] != lease:
        raise ValueError("采购记录已更新，请刷新。")
    return r


def _release(key, lease, error, retry_seconds=120):
    with _write() as c:
        r = _owned(c,key,lease)
        state = "unknown" if r["status"] in ("creating","paying") else r["status"]
        due = 0 if not r["number"] or state in TERMINAL else _now()+retry_seconds
        c.execute("""UPDATE procurement_orders SET status=?,error=?,lease='',due=?,revision=revision+1
                  WHERE store_id=? AND order_id=?""",(state,error,due,*key))


def _merge_parcels(previous, incoming):
    parcels = {}
    for x in previous + incoming:
        number = str(x.get("number") or "").strip()
        if number and not re.search(r"[*＊●•]", number):
            previous_item = parcels.get(number, {})
            company = x.get("company") or previous_item.get("company", "")
            parcels[number] = dict(number=number, company=company)
            shipped = x.get("shippedAt") or previous_item.get("shippedAt")
            if shipped:
                parcels[number]["shippedAt"] = shipped
    return list(parcels.values())


def _record(key,lease,detail,tracking=None,error=""):
    """Only a checked buyer receipt can populate actual costs. Never add freight again."""
    with _write() as c:
        r = _owned(c,key,lease)
        amounts = _verify_detail(r,detail,_read(r["destination"]))
        state = detail["status"]
        if state not in PAID + ("unpaid","refunded","closed","unknown"):
            state = "unknown"
        if state == "unpaid" and r["pay_at"] and _now()-r["pay_at"] < 300:
            state,error = "paying","已发起免密付款，等待 1688 确认，请勿重复支付。"
        if state == "unknown":
            error = "1688 尚未确认交易结果，请在买家后台核对。"
        if state == "refunded":
            error = "" if detail.get("fullRefund") is True else "1688 显示有退款，尚未确认原单已关闭并全额退款（含运费）。"
        if r["status"] in PAID and state not in PAID + ("refunded",):
            raise ValueError("订单状态异常，保留上次已付款记录。")
        if r["status"] in PAID and state in PAID and PAID.index(state)<PAID.index(r["status"]):
            state = r["status"]
        if r["status"] in ("refunded","closed") and r["status"]!=state:
            raise ValueError("已结束的订单状态异常。")
        parcels = _merge_parcels(json.loads(r["tracking"]), (detail.get("tracking") or []) + (tracking or []))
        packed = json.dumps(parcels,ensure_ascii=False)
        dirty = state != r["status"] or packed != r["tracking"] or any(amounts[k]!=r[k] for k in amounts)
        delay = {"paying":45,"unknown":180,"unpaid":900,"paid":1800,"shipped":7200}.get(state,0)
        if state=="shipped" and parcels:
            delay = 6*3600
        if state == "finished" and not parcels and _now() - r["updated"] < 3*86400:
            delay = 7200
        if state in PAID:
            o = c.execute("""SELECT o.*,s.owner_agent_id,s.removed_at FROM wb_orders o JOIN stores s ON s.id=o.store_id
                            WHERE store_id=? AND order_id=?""",key).fetchone()
            if not o or o["removed_at"] or (o["owner_agent_id"] or 0)!=r["owner"]:
                raise ValueError("店铺归属已变更，停止回填。")
            if o["cost"] not in (None,"",r["total"],amounts["total"]) or o["cost_invalid"]:
                raise ValueError("已有其他来源的成本，需人工核对。")
            c.execute("""UPDATE wb_orders SET cost=?,cost_invalid=0 WHERE store_id=? AND order_id=?""",
                      (amounts["total"],*key))
        c.execute("""UPDATE procurement_orders SET status=?,goods=?,freight=?,total=?,tracking=?,error=?,
                  lease='',due=?,revision=revision+1,sheet_dirty=MAX(sheet_dirty,?),
                  updated=CASE WHEN ? THEN ? ELSE updated END WHERE store_id=? AND order_id=?""",
                  (state, amounts["goods"], amounts["freight"],amounts["total"],packed,error,
                   _now()+delay if delay else 0,int(dirty),dirty,_now(),*key))


def _result(key,user):
    with _database() as c:
        return _view(c,_order(c,key,user),user,_owner(user))


def _pay(key, user, b, batch=False, *, retry=False):
    owner = _owner(user)
    with _database() as c:
        r = _row(c,key)
        _eligible(_order(c,key,user),r,owner,retry=retry)
        if not r["quote"] or b.get("confirm") is not True or r["quote_id"] != b.get("previewId"):
            raise ValueError("请重新预览并确认本单采购金额。")
        quote = _read(r["quote"])
        if bool(quote.get("retryOf")) != retry or (retry and (
                b.get("notBought") is not True or b.get("retryOf") != r["number"]
                or b.get("retryRevision") != r["revision"])):
            raise ValueError("请确认原单未扣款、尚未另行采购，并重新核对单号。")
        flow = _check_flow(r,quote,b)
        if bool(quote.get("batch")) != batch or (batch and (
                not quote.get("batchId") or b.get("batchId") != quote["batchId"]
                or (not retry and (r["status"] != "draft" or r["number"])))):
            raise ValueError("批量采购确认已失效或不属于本次勾选，请重新预览。")
        if batch and retry:
            _check_batch_retry(r,quote,b)
        if b.get("total") != quote["amounts"]["total"]:
            raise ValueError("确认金额不一致，请重新预览。")
        _revalidate(c,key,user,quote)
        account = _account(c,owner)
        client = _client(_read(account["credential"]))
    address = quote["address"]
    lease = secrets.token_hex(16)
    if client.signed() is not True:
        raise ValueError("免密签约不可用，请核对。")
    if retry:
        if _verify_closed(client, r, account) != quote["duplicateClose"]:
            raise ValueError("原采购单关闭信息已变化，请重新核价。")
    create = retry or not r["number"]
    if create:
        if _place(_address(client.addresses(),address["id"])) != _place(address):
            raise ValueError("地址已变化，请重新拉取。")
        if retry or _lines(r) or flow == "saleproxy":
            _check_selection(client, r)
        if _live_amounts(client, r, address, flow) != quote["amounts"]:
            raise ValueError("采购报价已变化，请重新确认金额。")
        _live_wb(key,quote["storeVersion"],owner)
    with _write() as c:
        current = _row(c,key)
        _eligible(_order(c,key,user),current,owner,retry=retry)
        _revalidate(c,key,user,quote)
        if current["quote_id"] != r["quote_id"] or current["revision"]!=r["revision"]:
            raise ValueError("采购信息或报价已更新，请刷新。")
        if retry:
            # Archive and reserve together only after final confirmation. A lost
            # create response must leave an unknown attempt, never a reusable quote.
            _archive_purchase(c,key,user,current,duplicate_close=quote["duplicateClose"])
            c.execute("""UPDATE wb_orders SET sheet_purchase_number='' WHERE store_id=? AND order_id=?
                         AND sheet_purchase_number=?""",(*key,current["number"]))
            c.execute("""UPDATE procurement_orders SET number='',goods='',freight='',total='',tracking='[]',
                         pay_at=0,error='',updated=?,sheet_dirty=1 WHERE store_id=? AND order_id=?""",(_now(),*key))
        _claim(c,key,"creating" if create else "unpaid",lease,user["id"],address)
        c.execute("UPDATE procurement_orders SET binding=?,order_flow=? WHERE store_id=? AND order_id=?",
                  (_account(c,owner)["fingerprint"],flow,*key))
    # Never hold a transaction across network I/O. Keep the reservation even after a lost response.
    if create:
        try:
            offer, lines = _offer(r["url"]), _lines(r)
            number = str(client.create_lines(offer, lines, address, flow=flow) if lines else
                         client.create(offer, r["spec_id"], r["quantity"], address, flow=flow))
            if not re.fullmatch("[1-9][0-9]{0,39}", number):
                raise ValueError("无有效订单号")
            with _write() as c:
                _owned(c,key,lease)
                if c.execute("SELECT 1 FROM procurement_refunds WHERE number=?",(number,)).fetchone():
                    raise ValueError("建单回执重复使用已归档的采购单号。")
                c.execute("""UPDATE procurement_orders SET number=?,status='unpaid',sheet_dirty=1,updated=?
                          WHERE store_id=? AND order_id=?""",(number,_now(),*key))
            r["number"] = number
            if retry:
                shared.event("1688 关闭后重新支付","WB {} · 已关闭未付款原单 {} · 新采购单 {}".format(
                    key[1],quote["retryOf"],number),key[0])
            else:
                shared.event("1688 创建采购单","WB {} · 采购单 {}".format(key[1],number),key[0])
        except Exception:
            _release(key,lease,"未取得可靠的建单回执。请到 1688 买家后台核对，已锁定重复采购。")
            return _result(key,user)
    number = r["number"]
    try:
        detail = client.detail(number)
        amounts = _verify_detail(r,detail,address)
        if detail["status"] != "unpaid" or amounts != quote["amounts"]:
            reason = "采购金额发生变化，请核对后确认原单付款。" if detail["status"]=="unpaid" else ""
            _record(key,lease,detail,error=reason)
            return _result(key,user)
        _live_wb(key,quote["storeVersion"],owner)
        with _write() as c:
            _owned(c,key,lease)
            _revalidate(c,key,user,quote)
            c.execute("""UPDATE procurement_orders SET status='paying',pay_at=?,error='',due=?
                      WHERE store_id=? AND order_id=?""",(_now(),_now()+300,*key))
    except Exception:
        _release(key,lease,"已保留原采购单，付款前未通过订单状态、金额、规格或地址核对。请同步后再检查。")
        return _result(key,user)
    try:
        shared.event("1688 发起免密付款","WB {} · 采购单 {} · 含运费 ¥{}".format(key[1],number,amounts["total"]),key[0])
        client.pay(number)
        _record(key,lease,client.detail(number))
    except Exception:
        _release(key,lease,"免密付款结果待核对，请同步原采购单，勿重复付款。")
    result = _result(key,user)
    shared.event("1688 付款回查","采购单 {} · {}".format(number,result["status"]),key[0])
    return result



def _refresh(key, user=None):
    lease = secrets.token_hex(16)
    with _write() as c:
        r = _row(c,key)
        if not r:
            raise ValueError("尚未发起采购。")
        if user:
            _order(c,key,user)
            if r["owner"] != _owner(user):
                raise PermissionError("采购单不属于当前主体。")
        elif r["due"] <= 0 or r["due"] > _now():
            return
        if r["lease"] and r["due"] > _now():
            raise ValueError("正在核对订单，请稍后再试。")
        if not r["number"]:
            if not user and r["status"]=="creating":
                _release_lost(c,key)
                return
            raise ValueError("尚未取得采购单号，请先在 1688 核实，勿重复下单。")
        acc = _account(c,r["owner"])
        if acc["fingerprint"] != r["binding"]:
            raise ValueError("当前授权与原采购账号不同，暂不回查。")
        _claim(c,key,r["status"],lease)
    try:
        client = _client(_read(acc["credential"]))
        detail = client.detail(r["number"])
        parcels = []
        if detail.get("status") in ("shipped","finished"):
            try:
                parcels = client.logistics(r["number"])
            except Exception:
                pass
        _record(key,lease,detail,parcels)
    except Exception:
        known_shipment = not user and r["status"]=="shipped" and json.loads(r["tracking"])
        error="暂时无法核对 1688 订单，请检查本主体授权及原采购单，勿重复下单。"
        delay=2*3600 if known_shipment else 120
        if not user and r["status"]=="paid" and r["error"]==error:
            delay=1800
        _release(key,lease,error,delay)
    if user:
        return _result(key,user)


def tracking_filter(q, user):
    """Eligible orders are paid purchases linked to this workspace, never sheet-only numbers."""
    if not user.get("id"):
        raise PermissionError("请先登录工作台。")
    if type(q.get("includeTracked", False)) is not bool:
        raise ValueError("请选择是否更新已有快递单号的订单。")
    sql = """SELECT p.store_id,p.order_id FROM procurement_orders p JOIN stores s ON s.id=p.store_id
             WHERE s.sandbox=0 AND s.removed_at IS NULL AND COALESCE(s.owner_agent_id,0)=p.owner
             AND p.owner=? AND p.number<>'' AND p.status IN ('paid','shipped','finished')"""
    args = [_owner(user)]
    start, end = q.get("paidFrom"), q.get("paidTo")
    if start or end:
        try:
            if not all(isinstance(d,str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}",d) for d in (start,end)):
                raise ValueError
            begin = datetime.fromisoformat(start).replace(tzinfo=orders_sync.BJ)
            stop = datetime.fromisoformat(end).replace(tzinfo=orders_sync.BJ) + timedelta(days=1)
            if stop <= begin:
                raise ValueError
            args.extend([int(begin.timestamp()),int(stop.timestamp())])
        except (ValueError, OverflowError, OSError):
            raise ValueError("请检查采购付款日期，开始日期不能晚于结束日期。") from None
        sql += " AND p.pay_at>0 AND p.pay_at>=? AND p.pay_at<?"
    return sql,args


def tracking_targets(c, rows, user, q):
    account = c.execute("SELECT fingerprint FROM procurement_accounts WHERE owner=?", (_owner(user),)).fetchone()
    targets = []
    counts = dict(missing=0, existing=0, undated=0, busy=0, unbound=0)
    for o in rows:
        key = o["store_id"],o["order_id"]
        r = _row(c,key)
        parcels = json.loads(r["tracking"])
        exists = bool(parcels)
        counts["existing" if exists else "missing"] += 1
        if any(not parcel.get("shippedAt") for parcel in parcels):
            counts["undated"] += 1
        if exists and not q.get("includeTracked"):
            continue
        if not account or r["binding"] != account[0]:
            counts["unbound"] += 1
        elif r["lease"] and r["due"] > _now():
            counts["busy"] += 1
        else:
            targets.append((key, r["number"], r["binding"], bool(q.get("includeTracked"))))
    return targets,dict(counts, eligible=len(targets))


def _tracking_context(c, target, user):
    key, number, binding, include_tracked = target
    actor = c.execute("SELECT * FROM users WHERE id=? AND enabled=1", (user["id"],)).fetchone()
    if not actor or not auth._parent_enabled(c,actor):
        raise PermissionError("账号已停用。")
    current = auth._public_user(actor)
    auth.require_feature(current,"orders")
    if current["role"] != user["role"] or _owner(current) != _owner(user):
        raise PermissionError("当前账号权限已变更。")
    _order(c,key,current)
    r = _row(c,key)
    acc = _account(c,_owner(current))
    if (not r or r["owner"] != _owner(current) or r["number"] != number or r["status"] not in PAID
            or not binding or binding != r["binding"] or binding != acc["fingerprint"]
            or (r["lease"] and r["due"] > _now()) or (not include_tracked and json.loads(r["tracking"]))):
        return None,None
    return r,acc


def _pull_parcels(target, user):
    key, number, _, _ = target
    with _database() as c:
        r, account = _tracking_context(c,target,user)
    if not r:
        return "skipped",0
    client = _client(_read(account["credential"]))
    # Query logistics directly. Some sellers only show the waybill on the buyer receipt.
    failed = False
    try:
        parcels = client.logistics(number)
    except AopError:
        parcels, failed = [], True
    if not parcels or any(not x.get("shippedAt") for x in parcels):
        try:
            detail = client.detail(number)
        except AopError:
            if not parcels:
                raise
        else:
            if detail["status"] not in PAID:
                return "skipped",0
            _verify_items(r,detail)
            parcels = _merge_parcels(parcels,detail.get("tracking") or [])
        if not parcels:
            return ("failed" if failed else "pending"),0
    # No lock during network calls. Recheck the actor, binding and original purchase before merging.
    with _write() as c:
        current, fresh = _tracking_context(c,target,user)
        if not current or fresh["version"] != account["version"]:
            return "skipped",0
        previous = json.loads(current["tracking"])
        merged = _merge_parcels(previous,parcels)
        if merged == previous:
            return ("unchanged" if merged else "pending"),0
        c.execute("""UPDATE procurement_orders SET tracking=?,sheet_dirty=1,revision=revision+1,updated=?
                      WHERE store_id=? AND order_id=?""",(json.dumps(merged,ensure_ascii=False),_now(),*key))
        return "updated",len(merged)-len(previous)


def pull_tracking(targets, user):
    """Background logistics lookup. No supplier mutations or Feishu imports."""
    counts = dict(updated=0, added=0, pending=0, unchanged=0, skipped=0, failed=0)
    for target in targets:
        try:
            result, added = _pull_parcels(target,user)
        except PermissionError:
            result, added = "skipped",0
        except Exception:
            result, added = "failed",0
        counts[result] += 1
        counts["added"] += added
    detail = ("共 {total} 笔，更新 {updated} 笔，新增快递单号 {added} 个。暂未返回 {pending} 笔，"
              "无变化 {unchanged} 笔，跳过 {skipped} 笔，失败 {failed} 笔。").format(total=len(targets),**counts)
    issues = counts["failed"] + counts["skipped"]
    if issues:
        detail += "请检查原采购账号授权或单笔同步订单与物流。"
    return dict(detail=detail, jobState=("失败" if issues == len(targets) else "部分完成") if issues else "完成")


def _release_lost(c,key):
    c.execute("""UPDATE procurement_orders SET status='unknown',lease='',due=0,error=?
              WHERE store_id=? AND order_id=?""", ("未取得建单回执，请在买家后台核对，勿重复下单。",*key))


def post(action, b, user):
    auth.require_feature(user, "orders")
    if not user.get("id"):
        raise PermissionError("请先登录工作台。")
    if action in ("address","addresses","sign-status","connect-official","source-mode"):
        return _configure(action,b,user)
    if action in ("batch-confirm","batch-retry-confirm"):
        auth.require_feature(user, "purchase_pay")
        return _confirm_batch(b,user,retry=action == "batch-retry-confirm")
    key = str(b.get("store") or ""), str(b.get("orderId") or "")
    with _database() as c:
        _order(c,key,user)
    if action == "save":
        return _save(b,user,key)
    if action == "source":
        with _database() as c:
            acc = _account(c,_owner(user))
        return _product(_client(_read(acc["credential"])),str(b.get("url") or ""))
    if action == "refresh":
        return _refresh(key,user)
    if action == "repurchase":
        auth.require_feature(user, "purchase_pay")
        return _repurchase(key,user,b)
    if action in ("retry-preview","retry-pay","batch-retry-preview","batch-retry-pay"):
        auth.require_feature(user, "purchase_pay")
        fn = _preview if action.endswith("-preview") else _pay
        return fn(key,user,b,batch=action.startswith("batch-"),retry=True)
    if action in ("preview","pay","batch-preview","batch-pay"):
        auth.require_feature(user, "purchase_pay")
        fn = _preview if action in ("preview","batch-preview") else _pay
        return fn(key,user,b,batch=action.startswith("batch-"))
    raise ValueError("未知 1688 采购操作。")


_worker_lock = threading.Lock()


def _due():
    with _database() as c:
        return [tuple(row) for row in c.execute("""SELECT p.store_id,p.order_id FROM procurement_orders p
            JOIN stores s ON s.id=p.store_id AND s.removed_at IS NULL AND s.sandbox=0
              AND COALESCE(s.owner_agent_id,0)=p.owner
            JOIN procurement_accounts a ON a.owner=p.owner AND (p.number='' OR p.binding=a.fingerprint)
            WHERE p.due>0 AND p.due<=? AND (p.owner=0 OR EXISTS
               (SELECT 1 FROM users u WHERE u.id=p.owner AND role='agent' AND enabled=1))
            ORDER BY p.due LIMIT 12""",(_now(),))]


def tick():
    # Query only. Automatic work never calls order creation or payment.
    if not _worker_lock.acquire(blocking=False):
        return
    def run(keys):
        try:
            for key in keys:
                try:
                    _refresh(key)
                except Exception:
                    shared.event("1688 订单回查","同步中断，稍后重试",key[0],level="error")
        finally:
            _worker_lock.release()
    try:
        keys = _due()
        if keys:
            threading.Thread(target=run,args=(keys,),name="1688-reconcile",daemon=True).start()
        else:
            _worker_lock.release()
    except Exception:
        _worker_lock.release()
        raise

