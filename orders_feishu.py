"""Feishu Sheets integration. Existing procurement cells belong to the buyer."""

import base64
import hashlib
import io
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.request
from decimal import Decimal
from urllib.parse import parse_qsl, quote, urlsplit, urlunsplit
from datetime import date, timedelta

import orders_sync as orders
import shared

# A deletion waits only for a started sheet write, not an entire WB order sync.
WRITE_LOCK = threading.RLock()
TITLE = "WB FBS 采购订单"
ROW_MISMATCH = "订单的店铺、下单时间或商品信息不符，或采购表出现重复，请核对后重试"
FIELDS = (
    ("order_id", "FBS订单编号"),
    ("image", "商品图片"),
    ("seller_price", "下单卖家折后售价（元）"),
    ("created_at", "下单时间（北京）"),
    ("cost", "采购成本（元）"),
    ("ratio", "成本占比（%）"),
    ("warehouse", "仓库"),
    ("store_name", "店铺"),
    ("article", "卖家货号"),
    ("nm_id", "WB商品编号"),
    ("threshold", "预警阈值（%）"),
    ("order_amount", "订单折算金额"),
    ("purchase_url", "采购链接"),
    ("purchase_spec", "采购规格"),
)
# Keep the existing 14 headings valid. Add missing procurement columns on
# established tabs only when this tenant actually has a purchase to sync.
PROCUREMENT_FIELDS = (
    ("purchase_number", "采购单号"),
    ("purchase_tracking", "采购快递"),
    ("purchase_freight", "国内快递费（元）"),
    ("purchase_note", "备注"),
)
_ALIASES = {
    "采购单号": ("1688采购单号", "1688订单号"),
    "采购快递": ("采购快递单号", "国内快递单号"),
    "国内快递费（元）": ("国内快递费", "国内快递费(元)"),
    "备注": ("采购备注",),
}
HOST = "https://open.feishu.cn"
MAX_IMAGE = 8 * 1024 * 1024
WARNING_BACK_COLOR = "#FADBD8"
WARNING_TEXT_COLOR = "#C0392B"
NORMAL_BACK_COLOR = "#FFFFFF"
_CF_ENSURED = set()
_CF_LOCK = threading.Lock()
CDN_SUFFIXES = (
    "wbbasket.ru",
    "wbbasket.cn",
    "wbstatic.net",
    "wbcontent.net",
    "wildberries.cn",
    "wildberries.ru",
    "wb.ru",
    "wbbasket.com",
)


class FeishuError(ValueError):
    pass


_DIRECT_LOCK = threading.Lock()
_DIRECT_HOSTS = {}
_DIRECT_TTL = 900
_ROW_WRITES = ("/insert_dimension_range", "/move_dimension", "/values_batch_update",
               "/values_image", "/styles_batch_update")


def _clone_request(req):
    return urllib.request.Request(
        req.full_url,
        data=req.data,
        headers=dict(req.header_items()),
        method=req.get_method(),
    )


def _open_once(req, limit, timeout, direct=False):
    # ProxyHandler mutates Request.host/_tunnel_host in place; always open a fresh Request.
    fresh = _clone_request(req)
    handlers = [shared.NoRedirect()]
    if direct:
        handlers.append(urllib.request.ProxyHandler({}))
    with urllib.request.build_opener(*handlers).open(fresh, timeout=timeout) as res:
        data = res.read(limit + 1)
    if len(data) > limit:
        raise ValueError("接口响应超过大小限制")
    return data


def _get_bytes(req, limit, timeout=18):
    host = (urlsplit(req.full_url).hostname or "").lower()
    now = time.monotonic()
    with _DIRECT_LOCK:
        prefer_direct = bool(host and _DIRECT_HOSTS.get(host, 0) > now)
    modes = (True, False) if prefer_direct else (False, True)
    last_err = None
    for direct in modes:
        try:
            data = _open_once(req, limit, timeout, direct=direct)
            with _DIRECT_LOCK:
                if host:
                    if direct:
                        _DIRECT_HOSTS[host] = time.monotonic() + _DIRECT_TTL
                    elif prefer_direct:
                        _DIRECT_HOSTS.pop(host, None)
            return data
        except urllib.error.HTTPError:
            raise
        except (urllib.error.URLError, OSError) as exc:
            last_err = exc
            if req.full_url.endswith(_ROW_WRITES):
                # A row can change owners between attempts. Re-read the sheet before another write.
                raise
            if not direct and not urllib.request.getproxies():
                raise
    raise last_err


class SheetClient:
    def __init__(self, agent_id=None, *, credentials=None):
        self.token = ""
        self.agent_id = agent_id
        app, secret = credentials if credentials is not None else shared.feishu_credentials(agent_id=agent_id)
        if not app or not secret:
            raise FeishuError("尚未配置飞书 App ID 和 App Secret")
        auth = self.request(
            "/open-apis/auth/v3/tenant_access_token/internal", "POST", {"app_id": app, "app_secret": secret}
        )
        token = auth.get("tenant_access_token")
        if not isinstance(token, str) or not token.strip():
            raise FeishuError("未取得飞书应用授权，请核对 App ID 和 App Secret 后重试。")
        self.token = token.strip()

    def request(self, path, method="GET", body=None):
        if not path.startswith("/open-apis/") or ".." in path:
            raise ValueError("飞书接口路径无效")
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        raw = (
            None
            if body is None
            else json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        )
        req = urllib.request.Request(HOST + path, data=raw, headers=headers, method=method)
        for attempt in range(2):
            try:
                result = json.loads(_get_bytes(req, 24 * 1024 * 1024))
            except urllib.error.HTTPError as exc:
                if exc.code == 429 and not attempt and not path.endswith(_ROW_WRITES):
                    delay = exc.headers.get("Retry-After", "1")
                    if delay.isdigit() and 0 < int(delay) <= 12:
                        time.sleep(int(delay))
                        continue
                try:
                    payload = json.loads(exc.read(8192))
                except (ValueError, AttributeError):
                    payload = {}
                if not isinstance(payload, dict):
                    payload = {}
                code = payload.get("code", "")
                if path == "/open-apis/auth/v3/tenant_access_token/internal" and str(code) == "10014":
                    raise FeishuError("飞书鉴权失败（10014），请在当前工作台更新与 App ID 配对的 App Secret。") from None
                err_obj = payload.get("error") if isinstance(payload.get("error"), dict) else {}
                violations = [
                    str(v["subject"])
                    for v in (err_obj.get("permission_violations") or [])
                    if isinstance(v, dict) and v.get("subject") and re.fullmatch(r"[A-Za-z0-9:_-]{2,60}", str(v["subject"]))
                ]
                if violations:
                    hint = "：应用缺少权限 [{}]，请在飞书开放平台开通并发布版本（/wiki/ 链接需开通 wiki:wiki:readonly 或改用 /sheets/ 链接），并在表格右上角添加文档应用为可编辑".format(
                        " / ".join(violations[:4])
                    )
                elif exc.code in (400, 403):
                    hint = "，请检查应用身份电子表格权限及文档编辑授权"
                else:
                    hint = ""
                failure = FeishuError("飞书 HTTP {}，错误码 {}{}".format(exc.code, code, hint))
                failure.http_status = exc.code
                raise failure from None
            except (urllib.error.URLError, OSError, ValueError) as exc:
                # A slow range calculation can exceed the socket timeout. Only
                # repeat a read. A lost write response must be reconciled first.
                if method == "GET" and attempt == 0 and isinstance(exc, (OSError, json.JSONDecodeError)):
                    time.sleep(1)
                    continue
                failure = FeishuError("飞书连接或响应异常，下次同步将重新核对表格")
                cause = exc.reason if isinstance(exc, urllib.error.URLError) else exc
                failure.not_dispatched = isinstance(cause, (ConnectionRefusedError, socket.gaierror, ssl.SSLCertVerificationError))
                failure.definitely_unsent = failure.not_dispatched
                raise failure from None
            if not isinstance(result, dict) or type(result.get("code")) is not int:
                raise FeishuError("飞书响应缺少可核验的业务状态，下次同步将重新核对表格。")
            if result["code"] != 0:
                if path == "/open-apis/auth/v3/tenant_access_token/internal" and result.get("code") == 10014:
                    raise FeishuError("飞书鉴权失败（10014），请在当前工作台更新与 App ID 配对的 App Secret。")
                failure = FeishuError("飞书业务错误 {}，请检查表格授权及配置".format(result.get("code")))
                failure.business = True
                raise failure
            return result
        raise FeishuError("飞书请求受限")

    def resolve(self, url):
        u = urlsplit(url)
        if (
            u.scheme != "https"
            or not (u.hostname or "").endswith(".feishu.cn")
            or u.username
            or u.password
            or u.port not in (None, 443)
        ):
            raise FeishuError("请输入飞书官方知识库或电子表格 HTTPS 链接")
        match = re.fullmatch(r"/(wiki|sheets)/([A-Za-z0-9]+)/?", u.path)
        if not match:
            raise FeishuError("飞书链接须指向知识库节点或普通电子表格")
        kind, token = match.groups()
        if kind == "wiki":
            n = self.request("/open-apis/wiki/v2/spaces/get_node?token=" + token)["data"]["node"]
            if n["obj_type"] != "sheet":
                raise FeishuError("知识库节点须为普通电子表格")
            token = n["obj_token"]
        if not re.fullmatch("[A-Za-z0-9]+", token):
            raise FeishuError("电子表格标识无效")
        return token


def col(index):
    name = ""
    while index >= 0:
        index, letter = divmod(index, 26)
        name = chr(65 + letter) + name
        index -= 1
    return name


def _cell(value):
    if isinstance(value, list):
        return "".join(str(v.get("text", "")) if isinstance(v, dict) else str(v) for v in value)
    return value


def _purchase_link(cell):
    # A single Feishu hyperlink may display a product name instead of its URL.
    part = cell[0] if isinstance(cell, list) and len(cell) == 1 else cell
    if isinstance(part, dict) and part.get("type") == "url":
        from procurement import pdd_product_url
        href = str(part.get("link") or "").strip()
        if pdd_product_url(href):
            return href
    return str(_cell(cell) or "").strip()


def _has_image(value):
    if isinstance(value, list):
        return any(_has_image(v) for v in value)
    return isinstance(value, dict) and (value.get("type") == "embed-image" or bool(value.get("fileToken")))


def _canonical_feishu_url(source):
    u = urlsplit((source or "").strip())
    if u.scheme != "https" or not (u.hostname or "").endswith(".feishu.cn") or u.username or u.password:
        return ""
    return urlunsplit((u.scheme, u.netloc, u.path, "", ""))


def is_monthly_mode(agent_id=None):
    return shared.setting("feishu_monthly", "0", agent_id=agent_id) == "1"


def book_config(group="new", agent_id=None):
    if group == "old":
        return {
            "group": "old",
            "label": "老店铺采购表",
            "url": shared.setting("feishu_old_url", "", agent_id=agent_id).strip(),
            "sheet_id": shared.setting("feishu_old_sheet_id", "", agent_id=agent_id).strip(),
            "resolved_book_key": "feishu_old_resolved_book",
            "resolved_tab_key": "feishu_old_resolved_tab",
            "since": shared.setting("feishu_old_since", "", agent_id=agent_id).strip(),
        }
    return {
        "group": "new",
        "label": "新店铺采购表",
        "url": shared.setting("feishu_url", "" if agent_id is not None else orders.DEFAULT_FEISHU_URL, agent_id=agent_id).strip(),
        "sheet_id": shared.setting("feishu_sheet_id", "", agent_id=agent_id).strip(),
        "resolved_book_key": "feishu_resolved_book",
        "resolved_tab_key": "feishu_resolved_tab",
        "since": "",
    }


def _month_tab_key(group, month):
    prefix = "feishu_old_tab_" if group == "old" else "feishu_tab_"
    return prefix + month


def business_sheet_url(group="new", month=None, agent_id=None):
    cfg = book_config(group, agent_id=agent_id)
    canonical = _canonical_feishu_url(cfg["url"])
    if not canonical:
        return ""
    if is_monthly_mode(agent_id=agent_id):
        target_month = month or orders.datetime.now(orders.BJ).strftime("%Y-%m")
        tab = ""
        if shared.setting(cfg["resolved_book_key"], agent_id=agent_id) == canonical:
            tab = shared.setting(_month_tab_key(group, target_month), agent_id=agent_id)
        return canonical + "?sheet=" + tab if tab and re.fullmatch(r"[a-zA-Z0-9_-]+", tab) else canonical
    tab = cfg["sheet_id"]
    if not tab and shared.setting(cfg["resolved_book_key"], agent_id=agent_id) == canonical:
        tab = shared.setting(cfg["resolved_tab_key"], agent_id=agent_id)
    return canonical + "?sheet=" + tab if tab and re.fullmatch(r"[a-zA-Z0-9_-]+", tab) else ""


def _safe_cdn(url):
    u = urlsplit(url)
    host = (u.hostname or "").lower()
    if (
        u.scheme != "https"
        or u.username
        or u.password
        or u.port not in (None, 443)
        or not any(host == d or host.endswith("." + d) for d in CDN_SUFFIXES)
    ):
        raise ValueError("商品图片链接不是 WB 官方 HTTPS 图床")
    return u


def _windows_png(data):
    # Reuse the optional local decoder when installed. The Windows fallback only uses the standard library.
    try:
        import cv2
        import numpy
    except (ImportError, OSError):
        cv2 = None
    if cv2 is not None:
        try:
            img = cv2.imdecode(numpy.frombuffer(data, dtype=numpy.uint8), cv2.IMREAD_UNCHANGED)
            if img is not None and img.shape[0] * img.shape[1] <= 20000000:
                ok, png = cv2.imencode(".png", img)
                if ok and len(png) <= MAX_IMAGE:
                    return png.tobytes(), "png"
        except cv2.error:
            pass
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as im:
            if im.width * im.height <= 20000000:
                buf = io.BytesIO()
                im.save(buf, format="PNG")
                png = buf.getvalue()
                if len(png) <= MAX_IMAGE:
                    return png, "png"
    except Exception:
        pass
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        try:
            proc = subprocess.run(
                [ffmpeg, "-v", "error", "-i", "pipe:0", "-f", "image2pipe", "-vcodec", "png", "pipe:1"],
                input=data,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=18,
            )
            if proc.returncode == 0 and proc.stdout.startswith(b"\x89PNG\r\n\x1a\n") and len(proc.stdout) <= MAX_IMAGE:
                return proc.stdout, "png"
        except Exception:
            pass
    # WIC is the Windows image decoder. This process only receives image bytes.
    if os.name != "nt":
        raise ValueError("此 WebP 主图需要安装 Pillow、OpenCV 或 ffmpeg 图像解码器")
    ps = r"""$ErrorActionPreference='Stop'
Add-Type -AssemblyName PresentationCore
$src = New-Object System.IO.MemoryStream
[Console]::OpenStandardInput().CopyTo($src)
$src.Position=0
$dec=[Windows.Media.Imaging.BitmapDecoder]::Create($src,0,2)
$frame=$dec.Frames[0]
if ($frame.PixelWidth*$frame.PixelHeight -gt 20000000) { throw 'Oversize' }
$enc=New-Object Windows.Media.Imaging.PngBitmapEncoder
$enc.Frames.Add($frame)
$out=New-Object System.IO.MemoryStream
$enc.Save($out)
$out.Position=0
$out.CopyTo([Console]::OpenStandardOutput())"""
    exe = os.path.join(
        os.environ.get("SystemRoot", r"C:\Windows"),
        "System32",
        "WindowsPowerShell",
        "v1.0",
        "powershell.exe",
    )
    proc = subprocess.run(
        [
            exe,
            "-NoProfile",
            "-NonInteractive",
            "-EncodedCommand",
            base64.b64encode(ps.encode("utf-16-le")).decode("ascii"),
        ],
        input=data,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=18,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if proc.returncode or not proc.stdout.startswith(b"\x89PNG\r\n\x1a\n") or len(proc.stdout) > MAX_IMAGE:
        raise ValueError("本机无法解码此 WebP，请检查 Windows WebP 图像扩展或 OpenCV 解码器")
    return proc.stdout, "png"


def image_bytes(url):
    u = _safe_cdn(url)

    def download(target):
        return _get_bytes(
            urllib.request.Request(
                target, headers={"Accept": "image/jpeg,image/png,image/*", "User-Agent": "WB-Desk/1"}
            ),
            MAX_IMAGE,
        )

    def suffix(data):
        for magic, ext in (
            (b"\xff\xd8\xff", "jpg"),
            (b"\x89PNG\r\n\x1a\n", "png"),
            (b"GIF8", "gif"),
            (b"BM", "bmp"),
        ):
            if data.startswith(magic):
                return ext
        return None

    raw = download(url)
    kind = suffix(raw)
    if kind:
        return raw, kind
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        if u.path.lower().endswith(".webp"):
            try:
                jpg = download(urlunsplit((u.scheme, u.netloc, u.path[:-5] + ".jpg", u.query, "")))
                kind = suffix(jpg)
                if kind:
                    return jpg, kind
            except (ValueError, OSError):
                pass
        return _windows_png(raw)
    raise ValueError("商品图格式无法写入飞书")


class BusinessSheet:
    def __init__(self, api, existing_only=False, *, group="new", month=None, doc_cache=None, tabs_cache=None, agent_id=None):
        self.api = api
        self.existing_only = existing_only
        self.group = "old" if group == "old" else "new"
        self.month = month if (month and re.fullmatch(r"\d{4}-\d{2}", month)) else None
        self.agent_id = agent_id
        self.cfg = book_config(self.group, agent_id=agent_id)
        if not self.cfg["url"]:
            raise FeishuError("尚未配置{}的飞书电子表格链接".format(self.cfg["label"]))
        source = urlsplit(self.cfg["url"])
        self.source = urlunsplit((source.scheme, source.netloc, source.path, "", ""))
        self._tabs_cache = tabs_cache
        if doc_cache is not None and self.source in doc_cache:
            self.doc = doc_cache[self.source]
        else:
            self.doc = api.resolve(self.source)
            if doc_cache is not None:
                doc_cache[self.source] = self.doc
        self.base = "/open-apis/sheets/v2/spreadsheets/" + self.doc
        self.id = ""
        self.tab = self._select()
        self.id = self.tab["sheet_id"]
        self.grid = self.tab.get("grid_properties") or {}
        self.rows = max(1, int(self.grid.get("row_count") or 200))
        self.cols = max(1, int(self.grid.get("column_count") or 20))
        self.damaged_order_header = ""
        self.mapping = self._headers()
        if not existing_only:
            shared.set_setting(self.cfg["resolved_book_key"], self.source, agent_id=self.agent_id)
            if self.month:
                shared.set_setting(_month_tab_key(self.group, self.month), self.id, agent_id=self.agent_id)
            else:
                shared.set_setting(self.cfg["resolved_tab_key"], self.id, agent_id=self.agent_id)

    def _tabs(self, refresh=False):
        if not refresh and self._tabs_cache is not None and self.doc in self._tabs_cache:
            return self._tabs_cache[self.doc]
        tabs = self.api.request("/open-apis/sheets/v3/spreadsheets/" + self.doc + "/sheets/query")["data"][
            "sheets"
        ]
        if self._tabs_cache is not None:
            self._tabs_cache[self.doc] = tabs
        return tabs

    def _select(self):
        tabs = self._tabs()
        if self.month:
            target_title = self.month
            tab = next((t for t in tabs if t.get("title") == target_title), None)
            if tab is None:
                if self.existing_only:
                    raise FeishuError("找不到 {} 月份采购工作表，请核对配置".format(target_title))
                self.api.request(
                    self.base + "/sheets_batch_update",
                    "POST",
                    {"requests": [{"addSheet": {"properties": {"title": target_title}}}]},
                )
                tabs = self._tabs(refresh=True)
                tab = next((t for t in tabs if t.get("title") == target_title), None)
                if tab is None:
                    raise FeishuError("已请求创建 {} 月份工作表，暂未可见，请稍后重试".format(target_title))
            return tab
        chosen = self.cfg["sheet_id"]
        if not chosen and shared.setting(self.cfg["resolved_book_key"], agent_id=self.agent_id) == self.source:
            chosen = shared.setting(self.cfg["resolved_tab_key"], agent_id=self.agent_id)
        if chosen:
            tab = next((t for t in tabs if t.get("sheet_id") == chosen), None)
            if not tab:
                raise FeishuError("指定工作表不属于当前飞书文件，请核对工作表 ID")
            return tab
        # A deterministic business tab makes retries after timeouts recoverable.
        tab = next((t for t in tabs if t.get("title") == TITLE), None)
        if tab is None:
            if self.existing_only:
                raise FeishuError("找不到已导出订单的采购工作表，请核对配置")
            self.api.request(
                self.base + "/sheets_batch_update",
                "POST",
                {"requests": [{"addSheet": {"properties": {"title": TITLE}}}]},
            )
            tabs = self._tabs(refresh=True)
            tab = next((t for t in tabs if t.get("title") == TITLE), None)
            if tab is None:
                raise FeishuError("已请求创建独立订单页，暂未可见，请稍后重试")
        return tab

    def read(self, span, *, formulas=False):
        data = self.api.request(
            self.base
            + "/values/"
            + quote(self.id + "!" + span, safe="!:")
            + ("?valueRenderOption=Formula" if formulas else "?valueRenderOption=UnformattedValue")
        )
        values = data["data"]["valueRange"].get("values", [])
        return values or []

    def put(self, spans):
        for i in range(0, len(spans), 80):
            payload = [
                {"range": self.id + "!" + span, "values": [values]} for span, values in spans[i : i + 80]
            ]
            self.api.request(self.base + "/values_batch_update", "POST", {"valueRanges": payload})

    def _headers(self):
        width = min(self.cols, 200)
        first = self.read("A1:" + col(width - 1) + "1")
        self.header_fixes = {}
        self.damaged_order_header = ""
        labels = [str(_cell(v) or "").strip() for v in (first[0] if first else [])]
        if "采购规格" not in labels and labels.count("商品规格") == 1:
            labels[labels.index("商品规格")] = "采购规格"
        if not any(labels):
            if self.existing_only:
                raise FeishuError("采购工作表缺少已导出的表头，请核对配置")
            # A blank first row can sit above existing work. Never initialise over that layout.
            for start in range(2, self.rows + 1, 250):
                block = self.read("A{}:{}{}".format(start, col(width - 1), min(self.rows, start + 249)))
                if any(any(v is not None and v != "" for v in row) for row in block):
                    raise FeishuError("目标工作表已有内容且无采购表头，请使用独立空白页")
            labels = [title for _, title in FIELDS + PROCUREMENT_FIELDS]
            self._grow_cols(len(labels))
            self.put([("A1:" + col(len(labels) - 1) + "1", labels)])
        elif len(labels) >= len(FIELDS):
            # Infer only the two known failure locations on the original layout.
            different = {i for i,(_,t) in enumerate(FIELDS) if labels[i] != t}
            if (different and different <= {0,6}
                    and all(labels.count(t) == int(i not in different) for i,(_,t) in enumerate(FIELDS))
                    and (0 not in different or re.fullmatch(r"[0-9]{0,24}",labels[0]))
                    and (6 not in different or re.fullmatch(r"[a-zA-Z0-9_-]{0,32}",labels[6]))):
                self._verify_order_column(check_warehouse=6 in different)
                if 0 in different:
                    self.damaged_order_header = labels[0]
                self.header_snapshot = list(first[0])
                for i in different:
                    self.header_fixes[i] = FIELDS[i][1]
                    labels[i] = FIELDS[i][1]
        for _, title in FIELDS:
            if labels.count(title) != 1:
                raise FeishuError("目标表须为独立空白页或包含唯一采购列「{}」".format(title))
        mapping = {key: labels.index(title) for key, title in FIELDS}
        if labels.count("店铺标识") == 1:
            mapping["store_id"] = labels.index("店铺标识")
        self.ambiguous_purchase_columns = []
        for key, title in PROCUREMENT_FIELDS:
            found = [i for i, v in enumerate(labels) if v in (title,) + _ALIASES[title]]
            if len(found) > 1:
                self.ambiguous_purchase_columns.append(title)
            elif found:
                mapping[key] = found[0]
        return mapping

    def _grow_cols(self, width):
        if width > 200:
            raise FeishuError("采购表前 200 列没有足够空间，请在表头增加采购信息列。")
        if width > self.cols:
            self.api.request(self.base + "/dimension_range", "POST", {
                "dimension": {"sheetId": self.id, "majorDimension": "COLUMNS", "length": width-self.cols}
            })
            self.cols = width

    def ensure_purchase_columns(self):
        if self._headers() != self.mapping:
            raise FeishuError("采购表列顺序已变化，请重新同步。")
        if self.ambiguous_purchase_columns:
            raise FeishuError("采购表中存在重复列，请核对「{}」。".format("、".join(self.ambiguous_purchase_columns)))
        missing = [title for key, title in PROCUREMENT_FIELDS if key not in self.mapping]
        if not missing:
            return
        # Include formulas and untitled buyer columns, even if the first row looks blank.
        data = self.read("A1:{}1".format(col(min(200, self.cols)-1)), formulas=True)
        start = max(i+1 for i, v in enumerate(data[0]) if v not in (None, "", []))
        if start < min(200, self.cols):
            for first in range(2, self.rows + 1, 250):
                rows = self.read("{}{}:{}{}".format(col(start), first, col(min(200, self.cols)-1),
                                                    min(first+249, self.rows)), formulas=True)
                if any(any(v not in (None, "", []) for v in row) for row in rows):
                    start = self.cols
                    break
        if data != self.read("A1:{}1".format(col(min(200, self.cols)-1)), formulas=True):
            raise FeishuError("采购表列顺序已变化，请重新同步。")
        self._grow_cols(start + len(missing))
        self.put([("{}1:{}1".format(col(start), col(start + len(missing)-1)), missing)])
        self.mapping = self._headers()
        if any(key not in self.mapping for key, _ in PROCUREMENT_FIELDS):
            raise FeishuError("新增的采购表头尚未确认，将在下次同步时核对。")

    def _verify_order_column(self, check_warehouse=False):
        if self.rows < 3:
            raise FeishuError("老店铺表 A1 缺少订单编号表头，可交叉核验的数据行不足。")
        fields = {key: i for i, (key, _) in enumerate(FIELDS)}
        examples, warehouses = [], {}
        for row in self.read("A2:N{}".format(min(151, self.rows))):
            def value(key):
                i = fields[key]
                return str(_cell(row[i]) or "").strip() if i < len(row) else ""
            oid = value("order_id")
            if oid.isascii() and oid.isdigit():
                examples.append((oid, value("store_name"), value("article"), value("nm_id")))
                warehouses[oid] = value("warehouse")
        oids = sorted({row[0] for row in examples})
        proven, warehouse_proof = set(), set()
        if oids:
            with orders.database() as conn:
                known = {}
                for r in conn.execute("""SELECT o.order_id,o.store_name,o.article,o.nm_id,
                    COALESCE(NULLIF(w.name,''),o.warehouse_id) FROM wb_orders o
                    JOIN stores s ON s.id=o.store_id
                    LEFT JOIN wb_warehouses w ON w.store_id=o.store_id AND w.warehouse_id=o.warehouse_id
                    WHERE s.sandbox=0 AND s.removed_at IS NULL
                    AND s.owner_agent_id IS ? AND s.store_group=? AND o.order_id IN ("""
                    + ",".join("?" for _ in oids) + ")", [self.agent_id, self.group, *oids]):
                    known.setdefault(r["order_id"], set()).add(tuple(r[:4]))
                    if warehouses[r[0]] and warehouses[r[0]] == r[4]:
                        warehouse_proof.add(r[0])
            for row in examples:
                if row[0] not in known:
                    continue
                if not any(all(not observed or observed == saved for observed,saved in zip(row, record))
                           for record in known[row[0]]):
                    raise FeishuError("老店铺表 A1 缺少表头，现有行与订单的店铺、货号或 WB 商品编号不一致。")
                if all(row):
                    proven.add(row[0])
        if len(proven) < 2:
            raise FeishuError("采购表表头异常，未找到两条可核对店铺、货号和 WB 商品编号的订单。")
        if check_warehouse and len(proven & warehouse_proof) < 2:
            raise FeishuError("采购表 G1 异常，未找到两条可核验仓库的订单，已保留原表。")

    def repair_headers(self, remote, blocked):
        if not self.header_fixes or self.existing_only:
            return
        fixes = self.header_fixes.copy()
        if self.damaged_order_header:
            # Never discard a number that may be the only trace of an order.
            matches = [k for k in remote if k[1] == self.damaged_order_header]
            if len(matches) != 1 or matches[0] in blocked:
                fixes.pop(0, None)
            else:
                key = matches[0]
                with orders.database() as conn:
                    records = conn.execute("""SELECT o.* FROM wb_orders o JOIN stores s ON s.id=o.store_id
                        WHERE s.sandbox=0 AND s.removed_at IS NULL AND s.owner_agent_id IS ?
                        AND s.store_group=? AND o.order_id=?""",(self.agent_id,self.group,key[1])).fetchall()
                if (len(records)!=1 or self.row_key(records[0]["store_id"],records[0]["store_name"],key[1]) != key
                        or not _matches_order(dict(records[0]),remote[key][1],check_article=True)):
                    fixes.pop(0,None)
                else:
                    self.confirm_order_rows({remote[key][0]:key})
        if not fixes:
            return
        span = "A1:" + col(min(self.cols,200)-1) + "1"
        before = self.read(span,formulas=True)
        if not before or before[0] != self.header_snapshot:
            raise FeishuError("采购表首行已变更或含公式，暂停自动修复，请核对表头。")
        snapshot = shared.protect_text(json.dumps([self.doc,self.id,before[0]],ensure_ascii=False))
        with orders.database() as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS feishu_header_repairs(
                         id INTEGER PRIMARY KEY,at INTEGER NOT NULL,agent_id INTEGER,backup BLOB NOT NULL)""")
            conn.execute("INSERT INTO feishu_header_repairs(at,agent_id,backup) VALUES(?,?,?)",
                         (int(time.time()),self.agent_id,snapshot))
        self.put([(col(i)+"1:"+col(i)+"1",[fixes[i]]) for i in sorted(fixes)])
        if self._headers() != self.mapping or fixes.keys() & self.header_fixes.keys():
            raise FeishuError("飞书修复表头后回读不符，请重新核对。")

    def row_key(self, sid, store_name, order_id):
        if "store_id" in self.mapping:
            return (str(sid or "").strip(), str(order_id or "").strip())
        return (str(store_name or "").strip(), str(order_id or "").strip())

    def _order_block(self, span, first):
        """Avoid remote recalculation of hundreds of plain addition and ratio cells."""
        raw = self.read(span, formulas=True)
        cost, price, ratio = (self.mapping[key] for key in ("cost", "seller_price", "ratio"))
        block = []
        for number, cells in enumerate(raw, first):
            row = list(cells)
            standard_ratio = False
            for j, value in enumerate(row):
                text = value.get("text") if isinstance(value, dict) and value.get("type") == "formula" else value
                if not isinstance(text, str) or not text.startswith("="):
                    continue
                if j == ratio and text == _formula_cells(self, number)["ratio"]["text"]:
                    standard_ratio = True
                elif j == cost and re.fullmatch(
                    r"=[0-9]{1,9}(?:\.[0-9]{1,4})?(?:\+[0-9]{1,9}(?:\.[0-9]{1,4})?){0,9}", text
                ):
                    # Only literal, bounded nonnegative decimal amounts. Never
                    # execute sheet expressions or send the sum back to Feishu.
                    row[j] = orders.decimal_text(sum(Decimal(v) for v in text[1:].split("+")))
                else:
                    # Read the entire block again so a concurrent row move
                    # cannot pair a calculated cost with a different order.
                    return self.read(span)
            if standard_ratio:
                amount = _cell(row[cost]) if cost < len(row) else None
                seller = _cell(row[price]) if price < len(row) else None
                row[ratio] = orders.cost_state(amount, seller)["ratio"]
            block.append(row)
        return block

    def table(self):
        records, occupied, dup = {}, 1, set()
        self.incomplete_order_ids = set()
        end = col(min(self.cols, 200) - 1)
        use_sid = "store_id" in self.mapping
        for start in range(2, self.rows + 1, 350):
            block = self._order_block("A{}:{}{}".format(start, end, min(self.rows, start + 349)), start)
            for i, cells in enumerate(block, start):
                if not any(v is not None and v != "" for v in cells):
                    continue
                occupied = max(occupied, i)
                fields = {key: (cells[n] if n < len(cells) else None) for key, n in self.mapping.items()}
                store_val = str(_cell(fields["store_id" if use_sid else "store_name"]) or "").strip()
                oid_val = str(_cell(fields["order_id"]) or "").strip()
                k = (store_val, oid_val)
                if not store_val or not oid_val:
                    if oid_val:
                        self.incomplete_order_ids.add(oid_val)
                    continue
                if k in records:
                    dup.add(k)
                else:
                    records[k] = (i, fields)
        return records, occupied, dup

    def grow(self, last):
        if last > self.rows:
            self.api.request(
                self.base + "/dimension_range",
                "POST",
                {"dimension": {"sheetId": self.id, "majorDimension": "ROWS", "length": last - self.rows}},
            )
            self.rows = last

    def confirm_order_rows(self, expected):
        store_col = self.mapping["store_id" if "store_id" in self.mapping else "store_name"]
        order_col = self.mapping["order_id"]
        left, right = sorted((store_col,order_col))
        first, last = min(expected), max(expected)
        cells = self.read("{}{}:{}{}".format(col(left), first, col(right), last))
        for row_no, key in expected.items():
            values = cells[row_no-first] if row_no-first < len(cells) else []
            actual = tuple(str(_cell(values[i-left]) or "").strip() if i-left < len(values) else ""
                           for i in (store_col, order_col))
            if actual != key:
                raise FeishuError("飞书第 {} 行的店铺及订单号写后回读不符，将重新按原订单核对。".format(row_no))

    def check_append_space(self, first, last):
        for start in range(first, last+1, 100):
            for left in range(0, self.cols, 100):
                span = "{}{}:{}{}".format(col(left), start, col(min(self.cols,left+100)-1), min(last,start+99))
                area = self.read(span, formulas=True)
                for number, row in enumerate(area,start):
                    for column, cell in enumerate(row,left):
                        if cell is None or cell == "":
                            continue
                        if column == self.mapping["ratio"]:
                            formula = _formula_cells(self,number)["ratio"]
                            if cell == formula["text"] or cell == formula:
                                continue
                        raise FeishuError("飞书待新增行已有内容，已保留原行，请核对 {}{}。".format(col(column),number))

    def check_empty_rows(self, numbers):
        rows = sorted(numbers)
        first = prev = rows[0]
        for row in rows[1:]:
            if row != prev+1:
                self.check_append_space(first, prev)
                first = row
            prev = row
        self.check_append_space(first,prev)

    def image_slot(self, row, key):
        store = self.mapping["store_id" if "store_id" in self.mapping else "store_name"]
        order_id, image = self.mapping["order_id"], self.mapping["image"]
        data = self.read("A{}:{}{}".format(row, col(max(store,order_id,image)), row), formulas=True)
        cells = data[0] if data else []
        identity = tuple(str(_cell(cells[i]) or "").strip() if i < len(cells) else "" for i in (store,order_id))
        if identity != key:
            raise FeishuError("主图写入前订单所在行已变化，已保留原单元格。")
        return image >= len(cells) or cells[image] in (None,"",[])

    def fillable_prices(self, pending):
        """Read keys and prices together, preserving formulas that currently display as blank."""
        result = []
        numbers = sorted(pending)
        while numbers:
            first = numbers[0]
            stop = next((i for i,n in enumerate(numbers) if n-first>=100), len(numbers))
            block, numbers = numbers[:stop], numbers[stop:]
            values = self.read("A{}:{}{}".format(first,col(max(self.mapping.values())),block[-1]), formulas=True)
            for row in block:
                key, entry = pending[row]
                raw = values[row-first] if row-first<len(values) else []
                cells = {field:raw[c] if c<len(raw) else None for field,c in self.mapping.items()}
                actual = self.row_key(_cell(cells.get("store_id")), _cell(cells["store_name"]), _cell(cells["order_id"]))
                if actual != key or not _matches_order(entry,cells,check_article=True):
                    raise FeishuError("售价补写前，订单所在行或商品信息发生了变化，将重新核对。")
                if cells["seller_price"] in (None,"",[]):
                    result.extend(self.write_row(row, {"seller_price":float(entry["seller_price"])}))
        return result

    def ref(self, key, row):
        return col(self.mapping[key]) + str(row)

    def write_row(self, row, updates):
        # Group contiguous system columns only. Existing procurement and image cells are skipped.
        points = sorted((self.mapping[key], value) for key, value in updates.items())
        runs = []
        for index, value in points:
            if not runs or index != runs[-1][0] + len(runs[-1][1]):
                runs.append((index, []))
            runs[-1][1].append(value)
        return [
            ("{}{}:{}{}".format(col(index), row, col(index + len(vals) - 1), row), vals)
            for index, vals in runs
        ]

    def write_image(self, row, raw, ext):
        cell = self.ref("image", row)
        self.api.request(
            self.base + "/values_image",
            "POST",
            {"range": self.id + "!" + cell + ":" + cell, "image": list(raw), "name": "product." + ext},
        )

    def set_row_styles(self, warn_rows, normal_rows):
        if not warn_rows and not normal_rows:
            return
        # Existing buyer columns (including their own colour coding) keep their styles.
        last_col = col(max(self.mapping[k] for k, _ in FIELDS))
        groups = (
            (warn_rows, WARNING_BACK_COLOR),
            (normal_rows, NORMAL_BACK_COLOR),
        )
        for rows, color in groups:
            ordered = sorted(set(rows))
            for i in range(0, len(ordered), 50):
                ranges = ["{}!A{}:{}{}".format(self.id, r, last_col, r) for r in ordered[i : i + 50]]
                self.api.request(
                    self.base + "/styles_batch_update",
                    "PUT",
                    {"data": [{"ranges": ranges, "style": {"backColor": color}}]},
                )

    def ensure_ratio_cf(self, threshold):
        """Ensure an instant native Feishu cellIs rule highlights ratio >= threshold in real time."""
        t_str = orders.decimal_text(threshold)
        if not t_str or "ratio" not in self.mapping:
            return
        cache_key = (self.doc, self.id, t_str)
        with _CF_LOCK:
            if cache_key in _CF_ENSURED:
                return
        ratio_col = col(self.mapping["ratio"])
        span = "{}!{}:{}".format(self.id, ratio_col, ratio_col)
        try:
            existing = self.api.request(
                self.base + "/condition_formats?sheet_ids=" + quote(self.id, safe="")
            )
            items = (existing.get("data") or {}).get("sheet_condition_formats") or []
            stale_ids = []
            already = False
            for item in items:
                if item.get("sheet_id") != self.id:
                    continue
                cf = item.get("condition_format") or {}
                if cf.get("rule_type") != "cellIs":
                    continue
                ranges = cf.get("ranges") or []
                if not any(
                    r == span or f"!{ratio_col}2:{ratio_col}" in r or f"!{ratio_col}:{ratio_col}" in r
                    for r in ranges
                ):
                    continue
                attrs = cf.get("attrs") or []
                formulas = attrs[0].get("formula") if attrs and isinstance(attrs[0], dict) else []
                op = attrs[0].get("operator") if attrs and isinstance(attrs[0], dict) else ""
                cf_id = cf.get("cf_id") or item.get("cf_id")
                if op == "greaterThanOrEqual" and formulas == [t_str] and not already:
                    already = True
                elif cf_id:
                    stale_ids.append({"sheet_id": self.id, "cf_id": cf_id})
            if stale_ids:
                self.api.request(
                    self.base + "/condition_formats/batch_delete",
                    "DELETE",
                    {"sheet_cf_ids": stale_ids},
                )
            if not already:
                self.api.request(
                    self.base + "/condition_formats/batch_create",
                    "POST",
                    {
                        "sheet_condition_formats": [
                            {
                                "sheet_id": self.id,
                                "condition_format": {
                                    "ranges": [span],
                                    "rule_type": "cellIs",
                                    "attrs": [{"operator": "greaterThanOrEqual", "formula": [t_str]}],
                                    "style": {
                                        "back_color": WARNING_BACK_COLOR,
                                        "text_color": WARNING_TEXT_COLOR,
                                        "font": {"bold": True},
                                    },
                                },
                            }
                        ]
                    },
                )
            with _CF_LOCK:
                _CF_ENSURED.add(cache_key)
        except Exception:
            # Conditional format is an enhancement; never block cost sync or row styling.
            pass


def _formula(text):
    return {"type": "formula", "text": "=" + text}


def _formula_cells(sheet, row):
    c, p = [sheet.ref(k, row) for k in ("cost", "seller_price")]
    amount = "IFERROR(VALUE({}),-1)".format(c)
    blank = 'LEN(TRIM({}&""))=0'.format(c)
    valid = "AND(NOT({b}),{a}>=0,ISNUMBER({p}),{p}>0)".format(b=blank, a=amount, p=p)
    ratio = _formula('IF({valid},ROUND({a}/{p}*100,4),"")'.format(valid=valid, a=amount, p=p))
    return {"ratio": ratio}


def _warehouse_map(entries):
    store_ids = sorted({str(e["store_id"]) for e in entries})
    names = orders.warehouse_names(store_ids)
    missing_stores = {
        str(e["store_id"])
        for e in entries
        if str(e.get("warehouse_id") or "").strip()
        and (str(e["store_id"]), str(e.get("warehouse_id") or "").strip()) not in names
    }
    for sid in sorted(missing_stores):
        try:
            orders.sync_warehouses(shared.store(sid))
        except Exception:
            pass
    if missing_stores:
        names = orders.warehouse_names(store_ids)
    return names


def _warehouse_label(names, entry):
    wid = str(entry.get("warehouse_id") or "").strip()
    if not wid:
        return ""
    return names.get((str(entry["store_id"]), wid)) or wid


def _sheet_cost(raw):
    value = _cell(raw)
    if value is None or (isinstance(value, str) and not value.strip()):
        return None, 0
    dec = orders.decimal_value(value)
    return (None, 1) if dec is None or dec < 0 else (orders.decimal_text(dec), 0)


def _same(a, b):
    if a in (None, "") and b in (None, ""):
        return True
    if isinstance(b, (int, float)):
        return orders.decimal_value(a) == orders.decimal_value(b)
    return str(a) == str(b)


def _tracked_offer(value):
    """Read a single unambiguous offer ID. Never visit or rewrite a shared URL."""
    if not isinstance(value, str) or len(value)>4096 or re.search(r"[\x00-\x1f]",value):
        return None
    try:
        url = urlsplit(value.strip())
        if url.fragment or "\\" in value:
            return None
        params = parse_qsl(url.query, keep_blank_values=True, strict_parsing=True, max_num_fields=30) if url.query else []
        tags = dict(params)
        if len(tags) != len(params):
            return None
        if (url.scheme in ("http","https") and url.netloc.lower()=="detail.m.1688.com"
                and url.path=="/page/index.htm" and set(tags)=={"offerId"}
                and re.fullmatch(r"[1-9][0-9]{0,23}", tags["offerId"])):
            return tags["offerId"]
        if url.scheme != "https" or url.netloc.lower() != "detail.1688.com":
            return None
        match = re.fullmatch(r"/offer/([1-9][0-9]{0,23})\.html",url.path)
        if not match:
            return None
        oid = match.group(1)
        allowed = {"fromkv","spm","source","amug_biz","amug_fl_src"}
        keys = set(tags)
        if keys <= allowed:
            return oid
        if (keys <= allowed | {"sk"} and {"sk","fromkv","spm"} <= keys
                and re.fullmatch(r"[A-Za-z0-9_-]{4,32}",tags["sk"]) and not tags["sk"].isdigit()):
            return oid
        if keys == {"forcePC","offerId"} and tags["offerId"] == oid and tags["forcePC"].isdigit():
            return oid
        ads = {"_p_isad","clickid","cosite","sessionid","spm","tracelog"}
        if (keys in ({"sourceId","spm"}, {"kj_agent_plugin","fromkv"}, {"kj_agent_plugin","fromkv","token"},
                     ads, ads | {"sourceId"})
                and all(re.fullmatch(r"[A-Za-z0-9._:/=+-]{1,256}",v) and "://" not in v for v in tags.values())
                and ("token" not in tags or re.fullmatch(r"[A-Za-z0-9_+/=-]{64}",tags["token"]))):
            return oid
    except ValueError:
        pass
    return None


def _same_spec(cell, expected, quantity):
    """Only allow presentation differences. Retain every option and any explicit count."""
    if isinstance(cell, list):
        if not all(isinstance(x,str) or (isinstance(x,dict) and x.get("type")=="text"
                                        and not x.get("link")) for x in cell):
            return False
        cell = _cell(cell)
    if not isinstance(cell,str) or not isinstance(expected,str) or cell.lstrip().startswith("="):
        return False
    def tidy(text):
        return re.sub(r"\s*([:/])\s*", r"\1", re.sub(r"\s+", " ", text.strip()).replace("：",":").replace("／","/"))
    actual = tidy(cell)
    if not actual or not expected.strip():
        return False
    if actual == tidy(expected):
        return True
    if "；" in expected or re.search(r" × [0-9]+$", expected):
        return False
    # The SKU label generated by the adapter is e.g. 颜色:黑色 / 尺码:M.
    parts = expected.split(" / ")
    labels = [re.fullmatch(r"[^:/：／\r\n]{1,32}[:：]\s*(.+)", part.strip()) for part in parts]
    choices = {tidy(expected)}
    if all(labels):
        choices.add(tidy("/".join(m.group(1) for m in labels)))
    if actual in choices:
        return True
    count = re.fullmatch(r"(.+?)(?:\s*[*×]\s*([1-9]\d{0,3})\s*(?:件|份|个)| × ([1-9]\d{0,3}))",actual)
    return bool(count and quantity and int(count[2] or count[3])==quantity and count[1] in choices)


def _purchase_matches(field, cell, value, *, exact=False, quantity=None):
    if field=="purchase_spec" and not exact and _same_spec(cell, value, quantity):
        return True
    if field != "purchase_url":
        return _same(_cell(cell), value)
    # A rich link can display a different URL from its real destination.
    # Never grant ownership of a manually decorated link through normalization.
    if isinstance(cell,list):
        if not cell:
            return _same("",value)
        if len(cell)!=1:
            return False
        cell = cell[0]
    parts = [cell]
    if isinstance(cell,dict):
        if cell.get("type") == "url" and cell.get("link"):
            parts = [cell["link"], cell.get("text") or cell["link"]]
        elif cell.get("type") == "text" and not cell.get("link"):
            parts = [cell.get("text")]
        else:
            return False
    if all(_same(v,value) for v in parts):
        return True
    offer = None if exact else _tracked_offer(value)
    return bool(offer and all(_tracked_offer(v)==offer for v in parts))


def _active_rows(rows):
    """Discard rows fetched under a disconnected or superseded shop connection."""
    with orders.database() as conn:
        current = {r[0]:tuple(r[1:]) for r in conn.execute(
            "SELECT id,connection_version,owner_agent_id,store_group FROM stores WHERE sandbox=0 AND removed_at IS NULL")}
    return [r for r in rows if current.get(r["store_id"]) ==
            (r["connection_version"], r["owner_agent_id"], r["store_group"])]


def _entry_month(entry, monthly):
    if not monthly:
        return None
    ym = str(entry.get("created_at") or "")[:7]
    return ym if re.fullmatch(r"\d{4}-\d{2}", ym) else orders.datetime.now(orders.BJ).strftime("%Y-%m")


def _effective_cutoff(group, since_created, agent_id=None):
    cutoffs = []
    boundaries = (since_created, shared.setting("purchase_since", "", agent_id=agent_id),
                  book_config(group, agent_id=agent_id)["since"])
    for boundary in filter(None, boundaries):
        raw = str(boundary)
        if len(raw) == 10:
            raw += "T00:00:00+08:00"
        cutoffs.append(orders._timestamp(raw).astimezone(orders.BJ).isoformat(timespec="milliseconds"))
    return max(cutoffs) if cutoffs else None


def _verified_gap_anchor(sheet, key, cells):
    store_col = "s.id" if "store_id" in sheet.mapping else "o.store_name"
    with orders.database() as db:
        matches = db.execute("""SELECT o.created_at,o.article,o.nm_id FROM wb_orders o
            JOIN stores s ON s.id=o.store_id WHERE s.sandbox=0 AND s.removed_at IS NULL
            AND s.owner_agent_id IS ? AND s.store_group=? AND o.order_id=? AND """ + store_col + "=?",
            (sheet.agent_id,sheet.group,key[1],key[0])).fetchall()
    observed = tuple(str(_cell(cells.get(k)) or "").strip() for k in ("created_at","article","nm_id"))
    if len(matches) != 1 or (matches[0][0].replace("T", " ")[:19], *matches[0][1:]) != observed:
        raise FeishuError("补录位置两端的店铺、订单、下单时间或商品与本地记录不符。")


def _repair_gap(sheet, day, pending, remote, duplicates):
    """Reserve one contiguous chronological gap. Recovery always uses the original two order keys."""
    scope = json.dumps([sheet.agent_id,sheet.group,sheet.doc,sheet.id,day], separators=(",",":"))
    with orders.database() as db:
        db.execute("CREATE TABLE IF NOT EXISTS feishu_repair_gaps(scope TEXT PRIMARY KEY,plan TEXT NOT NULL)")
        saved = db.execute("SELECT plan FROM feishu_repair_gaps WHERE scope=?", (scope,)).fetchone()
    requested = {sheet.row_key(e["store_id"],e["store_name"],e["order_id"]):e for e in pending}
    if len(requested) != len(pending):
        raise FeishuError("目标订单在采购表中的店铺与单号键不唯一，已暂停定向补写。")
    absent = [key for key in requested if key not in remote]
    if saved:
        before, after, planned = json.loads(saved[0])
        before, after = tuple(before), tuple(after)
        planned = list(map(tuple,planned))
        if set(absent) != {k for k in planned if k not in remote}:
            raise FeishuError("已保留历史订单插入段，请用原缺单清单核对后续补。")
    else:
        if not absent:
            return {}, {}, None
        first_time = requested[absent[0]]["created_at"].replace("T"," ")[:19]
        last_time = requested[absent[-1]]["created_at"].replace("T"," ")[:19]
        earlier, later = [], []
        overlaps = False
        for k, (row,cells) in remote.items():
            stamp = str(_cell(cells.get("created_at")) or "").strip()
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}",stamp):
                continue
            if stamp < first_time:
                earlier.append((row,k))
            if stamp > last_time:
                later.append((row,k))
            if first_time < stamp <= last_time:
                overlaps = True
        if overlaps:
            raise FeishuError("目标缺单横跨已有订单，请按相邻时间锚点分段核对。")
        if not later:
            return {}, {}, None
        if not earlier or len(absent)>5000:
            raise FeishuError("缺少明确的历史订单插入位置，或本段超过飞书单次插行限制。")
        lower, before = max(earlier)
        upper, after = min(later)
        if upper != lower + 1 or any(k in duplicates for k in (before,after)):
            raise FeishuError("历史订单分布在多个位置，或时间锚点间已有内容，请分段核对。")
        foreign_orders = {k[1] for k in remote} | sheet.incomplete_order_ids | {sheet.damaged_order_header}
        if any(k[1] in foreign_orders for k in absent) or any(k in duplicates for k in requested):
            raise FeishuError("历史补录清单中有重复或缺少店铺归属的订单，请先核对。")
        planned = absent

    if before not in remote or after not in remote or before in duplicates or after in duplicates:
        raise FeishuError("历史补录时间锚点已移动或重复，已暂停写入。")
    lower, before_cells = remote[before]
    upper, after_cells = remote[after]
    _verified_gap_anchor(sheet,before,before_cells)
    _verified_gap_anchor(sheet,after,after_cells)
    sheet.confirm_order_rows({lower:before,upper:after})
    if not saved:
        with orders.database() as db:
            won = db.execute("INSERT OR IGNORE INTO feishu_repair_gaps VALUES(?,?)",
                             (scope,json.dumps([before,after,planned]))).rowcount
        if not won:
            raise FeishuError("本段历史订单具有正在核对的插行任务。")
        try:
            start_index = upper-1
            sheet.api.request(sheet.base + "/insert_dimension_range","POST",{"dimension":{
                "sheetId":sheet.id,"majorDimension":"ROWS","startIndex":start_index,
                "endIndex":start_index+len(planned)}})
        except FeishuError as exc:
            if getattr(exc,"http_status",0) in (400,401,403,404,429):
                with orders.database() as db:
                    db.execute("DELETE FROM feishu_repair_gaps WHERE scope=?", (scope,))
            raise
        # Every column of each existing row moves together, including columns added by the buyer.
        for k,(pos,cells) in list(remote.items()):
            if pos >= upper:
                remote[k] = (pos+len(planned),cells)
        upper += len(planned)
        sheet.rows += len(planned)
    if upper-lower-1 != len(planned):
        raise FeishuError("原插行请求结果尚待核对，当前两端行距不符，未再次插行。")
    bounds = {lower:before,upper:after}
    sheet.confirm_order_rows(bounds)
    slots = {k:lower+i for i,k in enumerate(planned,1)}
    for key, pos in slots.items():
        if key in duplicates or (key in remote and remote[key][0] != pos):
            raise FeishuError("已写入的历史订单与预留行位置不一致。")
    empty = [pos for key,pos in slots.items() if key not in remote]
    if empty:
        sheet.check_empty_rows(empty)
    return slots,bounds,scope


def _visit_books(buckets, result, stage, process, existing_only=False):
    clients, doc_caches, tab_caches = {}, {}, {}
    for (aid, group, month), entries in sorted(
        buckets.items(), key=lambda kv: (kv[0][0] or 0, kv[0][1], kv[0][2] or "")
    ):
        source = ("老店铺" if group == "old" else "新店铺") + (" " + month if month else "")
        scope_ids = sorted({entry["store_id"] for entry in entries})
        try:
            if not book_config(group, agent_id=aid)["url"]:
                raise FeishuError("尚未配置{}的飞书电子表格链接".format(source))
            if aid not in clients:
                clients[aid] = SheetClient() if aid is None else SheetClient(agent_id=aid)
            sheet = BusinessSheet(
                clients[aid], existing_only=existing_only, group=group, month=month, agent_id=aid,
                doc_cache=doc_caches.setdefault(aid, {}), tabs_cache=tab_caches.setdefault(aid, {}),
            )
            process(sheet, entries, aid, group)
        except Exception as exc:
            orders._issue_summary(result, scope_ids[0], stage, source, exc)
            for sid in scope_ids[1:]:
                orders._issue(sid, stage, source, exc)
        else:
            with orders.database() as conn:
                conn.executemany("DELETE FROM order_sync_issues WHERE store_id=? AND stage=? AND item=?",
                                 [(sid, stage, source) for sid in scope_ids])


def _settled_table(sheet, snapshot):
    from feishu_order_sort import settle_before_write

    remote, last, duplicates = snapshot
    if settle_before_write(sheet, remote, duplicates, agent_id=sheet.agent_id, group=sheet.group):
        return sheet.table()
    return remote, last, duplicates


def _load_purchases(sheet, entries):
    """Lookup by tenant, store and order, never by article or order number alone."""
    scope = sheet.agent_id or 0, sheet.doc, sheet.id
    with orders.database() as db:
        for start in range(0, len(entries), 350):
            group = {(e["store_id"], e["order_id"]): e for e in entries[start:start+350]}
            args = [v for key in group for v in key]
            for p in db.execute("""SELECT p.store_id,p.order_id,p.owner,p.status,p.url,p.spec,p.number,p.quantity,p.spec_id,
                    p.total,p.freight,p.tracking,p.note,p.sheet_dirty,p.revision,r.receipt,o.cost,
                    v.signature AS review_signature,
                    (SELECT group_concat(h.number) FROM procurement_refunds h WHERE h.owner=p.owner
                     AND h.store_id=p.store_id AND h.order_id=p.order_id) AS archived_numbers,
                    EXISTS(SELECT 1 FROM procurement_refunds h WHERE h.owner=p.owner AND h.kind='refunded'
                           AND h.store_id=p.store_id AND h.order_id=p.order_id) AS has_refund
                FROM procurement_orders p JOIN wb_orders o USING(store_id,order_id)
                LEFT JOIN procurement_sheet_receipts r ON r.owner=? AND r.doc=? AND r.tab=?
                    AND r.store_id=p.store_id AND r.order_id=p.order_id
                LEFT JOIN procurement_sheet_reviews v ON v.owner=p.owner AND v.store_id=p.store_id
                    AND v.order_id=p.order_id
                WHERE (p.store_id,p.order_id) IN (VALUES """ + ",".join("(?,?)" for _ in group) + ")",
                                (*scope,*args)):
                entry = group[p["store_id"], p["order_id"]]
                if p["owner"] != scope[0]:
                    # A shop that was reassigned cannot bring its old buyer's notes into another tenant.
                    entry["purchase_blocked"] = True
                    entry["cost"] = None
                else:
                    entry["purchase"] = dict(p)


def _receipt_number(sheet, cells):
    if "采购单号" in sheet.ambiguous_purchase_columns:
        return "采购表单号列重复"
    if "purchase_number" in sheet.mapping:
        return str(_cell(cells.get("purchase_number")) or "").strip()


def _store_ack(db, ack, exported=False):
    # Recheck inside the UPDATE. Payment may have started during the Feishu round trip.
    locked = """EXISTS (SELECT 1 FROM procurement_orders p
        WHERE p.store_id=wb_orders.store_id AND p.order_id=wb_orders.order_id AND p.status<>'draft')"""
    def current_values():
        for cost,invalid,warn,sid,oid,_,number in ack:
            # A scheduled read can still see the archived receipt after replacement.
            # Only discard that exact receipt. A manually entered cost or different
            # number must keep blocking a second payment.
            if number and not invalid:
                old = db.execute("""SELECT h.total,h.kind FROM procurement_refunds h JOIN procurement_orders p
                    USING(owner,store_id,order_id) WHERE h.number=? AND h.store_id=? AND h.order_id=?""",
                                 (number,sid,oid)).fetchone()
                if old and (cost is None or (old["kind"] == "refunded" and
                            orders.decimal_value(cost) == orders.decimal_value(old["total"]))):
                    number,cost = "",None
            yield cost,invalid,warn,number,sid,oid

    db.executemany("""UPDATE wb_orders SET
        cost=CASE WHEN {0} THEN cost ELSE ? END,
        cost_invalid=CASE WHEN {0} THEN cost_invalid ELSE ? END,
        sheet_warned=?, sheet_purchase_number=COALESCE(?,sheet_purchase_number),
        sheet_managed=1 WHERE store_id=? AND order_id=?""".format(locked)
        + ("" if exported else " AND sheet_managed=1"),
        current_values())


def _purchase_values(p):
    fields = {
        "purchase_url": p["url"], "purchase_spec": p["spec"], "purchase_number": str(p["number"] or ""),
        "purchase_note": p["note"],
    }
    if p["status"] in ("paid", "shipped", "finished", "refunded"):
        # wb_orders.cost is the confirmed total. Freight is its breakdown, not an extra charge.
        if p["cost"] not in ("",None):
            fields["cost"] = float(p["cost"])
        if p["freight"] not in ("",None):
            fields["purchase_freight"] = float(p["freight"])
        fields["purchase_tracking"] = "\n".join(dict.fromkeys(
            "{} {}".format(item.get("company") or "", item["number"]).strip()
            for item in json.loads(p["tracking"] or "[]") if item.get("number")))
    elif p.get("has_refund"):
        # Clear the superseded cost only if the sheet still matches our receipt.
        fields.update(cost="",purchase_freight="",purchase_tracking="")
    return fields


def _review_value(field, cell):
    """Summarise discrepancies without storing share tokens, formulas or attachment identifiers."""
    parts = cell if isinstance(cell,list) else [cell]
    for part in parts:
        if isinstance(part,dict):
            kind = part.get("type")
            if kind == "embed-image":
                return "图片规格" if field=="purchase_spec" else "图片"
            if kind not in ("text","url"):
                return "公式或富文本"
    value = _cell(cell)
    if value in (None,"",[]):
        return "空白"
    if field=="purchase_url":
        offer = _tracked_offer(value)
        if offer and _purchase_matches(field,cell,"https://detail.1688.com/offer/"+offer+".html"):
            return "1688 商品 " + offer
        if isinstance(value,str) and value.startswith("https://mobile.yangkeduo.com/"):
            return "拼多多链接（请核对原表）"
        return "其他链接或文本（请核对原表）"
    if field in ("purchase_note","purchase_tracking"):
        return "已填写（请核对原记录）"
    text = str(value).strip()
    if text.startswith("=") or re.search(r"https?://|(?:token|session|secret)=",text,re.I):
        return "请核对原记录"
    return text[:180]+("…" if len(text)>180 else "")


def _review_signature(sheet, row, cells, p):
    # Re-evaluate a protected row if it moves, either source changes, or the workbook changes.
    observed = {k:cells.get(k) for k in ("cost","purchase_url","purchase_spec","purchase_number",
                                        "purchase_tracking","purchase_freight","purchase_note")}
    state = [sheet.doc,sheet.id,row,p["revision"],p["status"],_purchase_values(p),observed]
    if p["status"] in ("paid","shipped","finished"):
        state.append("verified-paid-items-v1")
    return hashlib.sha256(json.dumps(state,sort_keys=True,default=str).encode()).hexdigest()


def _review_summary(sheet, row, cells, p, names):
    local = _purchase_values(p)
    differences = []
    for field,title in FIELDS + PROCUREMENT_FIELDS:
        if title in names:
            differences.append(dict(label=title, sheet=_review_value(field,cells.get(field)),
                                    local=_review_value(field,local.get(field))))
    return dict(group=sheet.group, month=sheet.month or "", row=row, fields=differences)


def _verified_purchase_rows(sheet, pending):
    """Re-read row identity and formulas just before and after writing a bounded batch."""
    numbers = sorted(pending)
    while numbers:
        first = numbers[0]
        stop = next((i for i,n in enumerate(numbers) if n-first >= 100),len(numbers))
        block, numbers = numbers[:stop], numbers[stop:]
        rows = sheet.read("A{}:{}{}".format(first, col(max(sheet.mapping.values())), block[-1]), formulas=True)
        for row in block:
            key, entry = pending[row]
            raw = rows[row-first] if row-first < len(rows) else []
            cells = {k:raw[i] if i<len(raw) else None for k,i in sheet.mapping.items()}
            actual = sheet.row_key(_cell(cells.get("store_id")), _cell(cells["store_name"]), _cell(cells["order_id"]))
            if actual != key or not _matches_order(entry,cells,check_article=True):
                raise FeishuError("1688 采购回填时订单所在行或商品信息已变化，下次同步将重新核对。")
            yield row, cells


def _paid_source(p):
    """A saved link, a remembered SKU or a previous payment attempt is not a paid receipt."""
    import procurement
    if (p["status"] not in procurement.PAID or not p["number"] or not p["spec"]
            or p["spec"].lstrip().startswith("=") or not _tracked_offer(p["url"])):
        return None
    with orders.database() as db:
        order = procurement._row(db,(p["store_id"],p["order_id"]))
        account = procurement._account(db,p["owner"],False)
        if (not account or not order or not order["binding"] or order["binding"] != account["fingerprint"]
                or any(order[k] != p[k] for k in ("owner","revision","number","status","url","spec","quantity"))
                or not order["destination"] or not (order["spec_id"] or procurement._lines(order))
                or order["lease"] or orders.decimal_value(p["cost"]) != orders.decimal_value(order["total"])):
            return None
    return order,account


def _paid_item_verified(p):
    import procurement
    source = _paid_source(p)
    if not source:
        return False
    order,account = source
    client = procurement._client(procurement._read(account["credential"]))
    detail = client.detail(order["number"])
    return (detail.get("status") in procurement.PAID and
            procurement._verify_detail(order,detail,procurement._read(order["destination"])) == procurement._money(order))


def _safe_paid_cell(cell):
    parts = cell if isinstance(cell,list) else [cell]
    for part in parts:
        if isinstance(part,dict):
            if part.get("type") not in ("url","text","embed-image"):
                return False
        elif isinstance(part,str) and part.lstrip().startswith("="):
            return False
    return True


def _backup_paid_fields(sheet, row, p, before):
    """Store the original cells, including embedded images, before replacing buyer input."""
    record = dict(owner=p["owner"],store=p["store_id"],order=p["order_id"],number=p["number"],
                  doc=sheet.doc,tab=sheet.id,row=row,cells=before)
    identity = json.dumps(record,sort_keys=True,ensure_ascii=False)
    key = hashlib.sha256(identity.encode()).hexdigest()
    directory = shared.DATA / "feishu-paid-originals"
    directory.mkdir(mode=0o700,exist_ok=True)
    path = directory / (key+".protected")
    if not path.exists():
        images = {}
        for value in before.values():
            for part in value if isinstance(value,list) else [value]:
                if not isinstance(part,dict) or part.get("type") != "embed-image":
                    continue
                token = part.get("fileToken")
                if not isinstance(token,str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,160}",token):
                    raise FeishuError("原规格图片无法识别，已保留原值。")
                req = urllib.request.Request(HOST+"/open-apis/drive/v1/medias/"+token+"/download",
                                             headers={"Authorization":"Bearer "+sheet.api.token})
                buf = _get_bytes(req,16*1024*1024)
                if not buf.startswith((b"\x89PNG\r\n",b"\xff\xd8\xff",b"GIF8",b"RIFF",b"BM")):
                    raise FeishuError("原规格图片未能备份，已保留原值。")
                images[token] = base64.b64encode(buf).decode()
        blob = shared.protect_text(json.dumps(dict(record=record,images=images),ensure_ascii=False))
        with os.fdopen(os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),"wb") as backup:
            backup.write(blob)
            backup.flush()
            os.fsync(backup.fileno())
    if json.loads(shared.reveal_text(path.read_bytes()))["record"] != record:
        raise FeishuError("飞书原值备份复核失败，已停止回填。")


def _sync_purchases(sheet, entries, remote, ack, result):
    """Preserve manual cells except the verified product fields of paid 1688 receipts."""
    accepted = {(r[3], r[4]): r[5] for r in ack}
    selected = []
    for entry in entries:
        p = entry.get("purchase")
        if not p or (entry["store_id"],entry["order_id"]) not in accepted:
            continue
        if not accepted[entry["store_id"],entry["order_id"]]:
            # Restored rows start blank. A receipt for a deleted row has no ownership here.
            p["receipt"] = None
        key = sheet.row_key(entry["store_id"],entry["store_name"],entry["order_id"])
        position,cells = remote[key]
        if (p["review_signature"] and p["receipt"] and not p["sheet_dirty"] and
                p["review_signature"] == _review_signature(sheet,position,cells,p)):
            result["review_count"] = result.get("review_count",0)+1
            continue
        closed_conflict = p["status"] == "closed" and any(
            cells.get(k) not in (None,"",[]) for k in ("cost","purchase_tracking"))
        if p["review_signature"] or closed_conflict or p["sheet_dirty"] or not p["receipt"] or any(
                not _purchase_matches(k, cells.get(k), v, quantity=p["quantity"]) for k,v in json.loads(p["receipt"]).items()):
            selected.append(entry)
    if not selected:
        return
    pending = {}
    for entry in _active_rows(selected):
        key = sheet.row_key(entry["store_id"],entry["store_name"],entry["order_id"])
        pending[remote[key][0]] = key,entry
    if not pending:
        return
    sheet.ensure_purchase_columns()
    spans, expected, conflicts, observed = [], {}, {}, {}
    paid_changes, retry_rows = {}, set()
    titles = dict(FIELDS + PROCUREMENT_FIELDS)
    for row, cells in _verified_purchase_rows(sheet, pending):
        p = pending[row][1]["purchase"]
        observed[row] = cells
        old = json.loads(p["receipt"] or "{}")
        values = _purchase_values(p)
        changes = {}
        expected[row] = old.copy()
        number = _receipt_number(sheet, cells)
        replacing = bool(number and number == old.get("purchase_number")
                         and number in (p.get("archived_numbers") or "").split(","))
        if replacing and not p["number"] and p["status"] in ("creating","unknown"):
            # Do not clear the previous receipt during creation or after a lost response.
            continue
        if number and number != values["purchase_number"] and not replacing:
            conflicts[row] = ["采购单号"]
            continue
        if p["status"] == "closed" or (replacing and not p.get("has_refund")):
            # An unpaid closure never owns a paid cost or a shipment in the sheet.
            unexpected = [titles[k] for k in ("cost","purchase_tracking")
                          if cells.get(k) not in (None, "", [])]
            if unexpected:
                conflicts[row] = unexpected
                continue
        for field, value in values.items():
            if value in ("", None) and field not in old:
                continue
            if not _purchase_matches(field, cells[field], value, quantity=p["quantity"]):
                if (field in old and not _purchase_matches(field, cells[field], old[field], exact=True)) or (
                    field not in old and cells[field] not in (None, "", [])):
                    conflicts.setdefault(row, []).append(titles[field])
                    continue
                changes[field] = value
            expected[row][field] = value
        if row in conflicts and p["number"] and p["status"] in ("paid","shipped","finished"):
            overrides = {k:values[k] for k in ("purchase_url","purchase_spec")
                         if titles[k] in conflicts[row] and _safe_paid_cell(cells[k])}
            if overrides and not number and "purchase_number" in changes and _paid_source(p):
                # Wait for a separate, verified read of the newly written order number.
                retry_rows.add(row)
            if overrides and number == p["number"]:
                try:
                    if _paid_item_verified(p):
                        if "purchase_spec" in overrides and p["spec_id"] and p["quantity"] > 1:
                            overrides["purchase_spec"] += " × " + str(p["quantity"])
                        _backup_paid_fields(sheet,row,p,{k:cells[k] for k in overrides})
                        paid_changes[row] = overrides
                except Exception:
                    # Never expose third-party payloads, addresses or media tokens.
                    retry_rows.add(row)
                    orders._issue_summary(result,p["store_id"],"采购凭据核验",p["order_id"],
                                          "未能复核 1688 实付记录或备份飞书原值，下次回读重试。")
        if replacing and row in conflicts:
            # Keep the original receipt together until the buyer resolves any edits.
            expected[row] = old
            continue
        spans.extend(sheet.write_row(row, changes))
    if paid_changes:
        # Receipt reads and image backups can be slow. Check physical row identity,
        # original cells and local revision again immediately before the write.
        for row,cells in _verified_purchase_rows(sheet,{n:pending[n] for n in paid_changes}):
            entry = pending[row][1]
            p = entry["purchase"]
            if (not _active_rows([entry]) or not _paid_source(p)
                    or _receipt_number(sheet,cells) != p["number"]
                    or any(cells[k] != observed[row][k] for k in paid_changes[row])):
                raise FeishuError("采购单或表格在核验期间发生变化，未覆盖原值，下次同步重试。")
            spans.extend(sheet.write_row(row,paid_changes[row]))
            for field,value in paid_changes[row].items():
                expected[row][field]=value
                conflicts[row].remove(titles[field])
            if not conflicts[row]:
                del conflicts[row]
    if spans:
        sheet.put(spans)
        for row, cells in _verified_purchase_rows(sheet, pending):
            observed[row] = cells
            for field, value in expected[row].items():
                if titles[field] not in conflicts.get(row, []) and not _purchase_matches(
                        field, cells[field], value, quantity=pending[row][1]["purchase"]["quantity"]):
                    raise FeishuError("1688 采购回填后内容未确认，将在下次同步时重新核对。")
    with orders.database() as db:
        db.execute("BEGIN IMMEDIATE")
        for row, (_, entry) in pending.items():
            p = entry["purchase"]
            args = p["owner"], p["store_id"], p["order_id"]
            db.execute("""INSERT OR REPLACE INTO procurement_sheet_receipts
                (owner,doc,tab,store_id,order_id,receipt) VALUES(?,?,?,?,?,?)""",
                (p["owner"],sheet.doc,sheet.id,p["store_id"],p["order_id"],json.dumps(expected[row])))
            # Only acknowledge this exact version. A concurrent edit keeps its dirty flag.
            acked = db.execute("""UPDATE procurement_orders SET sheet_dirty=0 WHERE owner=? AND store_id=?
                AND order_id=? AND revision=? AND status=? AND number=? AND tracking=?
                AND total=? AND freight=?""",
                (*args, p["revision"],p["status"],p["number"],p["tracking"],p["total"],p["freight"]))
            if not acked.rowcount:
                continue
            if row in paid_changes:
                result["paid_items_updated"] = result.get("paid_items_updated",0)+1
            if row in retry_rows:
                db.execute("UPDATE procurement_orders SET sheet_dirty=1 WHERE owner=? AND store_id=? AND order_id=?",args)
            else:
                db.execute("DELETE FROM order_sync_issues WHERE store_id=? AND stage='采购凭据核验' AND item=?",
                           (p["store_id"],p["order_id"]))
            if row in conflicts:
                fields = conflicts[row]
                summary = _review_summary(sheet,row,observed[row],p,fields)
                db.execute("""INSERT OR REPLACE INTO procurement_sheet_reviews
                              (owner,store_id,order_id,signature,summary) VALUES(?,?,?,?,?)""",
                           (*args,_review_signature(sheet,row,observed[row],p),json.dumps(summary,ensure_ascii=False)))
                message = "保留飞书原值，待核对「{}」。".format("、".join(fields))
                db.execute("""INSERT OR REPLACE INTO order_sync_issues(store_id,stage,item,message,created_at)
                              VALUES(?,'1688采购回填',?,?,?)""",
                           (p["store_id"],p["order_id"],message,orders.datetime.now(orders.BJ).isoformat(timespec="seconds")))
                result["review_count"] = result.get("review_count",0)+1
            else:
                db.execute("DELETE FROM procurement_sheet_reviews WHERE owner=? AND store_id=? AND order_id=?", args)
                db.execute("DELETE FROM order_sync_issues WHERE store_id=? AND stage='1688采购回填' AND item=?",
                           (p["store_id"],p["order_id"]))


def read_costs(result, store_ids=None):
    args = () if store_ids is None else tuple(map(str, store_ids))
    if store_ids is not None and not args:
        return
    query = """SELECT o.store_id,o.store_name,o.order_id,o.article,o.nm_id,o.seller_price,o.warehouse_id,o.sheet_warned,o.created_at,o.is_canceled,s.connection_version,s.store_group,s.owner_agent_id
             FROM wb_orders o JOIN stores s ON s.id=o.store_id
             WHERE s.sandbox=0 AND s.removed_at IS NULL AND o.sheet_managed=1
             ORDER BY o.created_at,o.store_id,o.order_id"""
    if args:
        query = query.replace(
            "ORDER BY", "AND o.store_id IN (" + ",".join("?" for _ in args) + ") ORDER BY"
        )
    with orders.database() as conn:
        keys = [dict(r) for r in conn.execute(query, args).fetchall()]
    if not keys:
        return
    wh_names = _warehouse_map(keys)
    link_map = orders.purchase_link_map(sorted({str(k["store_id"]) for k in keys}))
    buckets = {}
    monthly = {}
    for entry in keys:
        aid = entry.get("owner_agent_id")
        group = "old" if entry.get("store_group") == "old" else "new"
        if aid not in monthly:
            monthly[aid] = is_monthly_mode(agent_id=aid)
        month = _entry_month(entry, monthly[aid])
        buckets.setdefault((aid, group, month), []).append(entry)
    def process(sheet, group_keys, aid, group):
        threshold = orders.current_threshold(agent_id=aid)
        cutoff = _effective_cutoff(group, None, aid)
        sheet.ensure_ratio_cf(threshold)
        snapshot = sheet.table()
        group_keys = _active_rows(group_keys)
        if not group_keys:
            return
        remote, _, duplicates = _settled_table(sheet, snapshot)
        duplicates = _ambiguous_sheet_orders(sheet,group_keys,remote,duplicates,check_article=True)
        _load_purchases(sheet, group_keys)
        # First learn any buyer-filled purchase_url in chronological order so newer edits win,
        # and so repeat orders in the same sheet immediately benefit in the pass below.
        learned = []
        for entry in group_keys:
            sid, oid = entry["store_id"], entry["order_id"]
            art = str(entry.get("article") or "").strip()
            if not art or entry.get("purchase") or entry.get("purchase_blocked"):
                continue
            key = sheet.row_key(sid, entry["store_name"], oid)
            if key in duplicates or key not in remote:
                continue
            _, cells = remote[key]
            sheet_url = _purchase_link(cells.get("purchase_url"))
            if sheet_url and link_map.get((sid, art)) != sheet_url:
                link_map[(sid, art)] = sheet_url
                learned.append((sid, art, sheet_url, "feishu"))
        if learned:
            orders.save_purchase_links(learned, overwrite=True)
        for start in range(0, len(group_keys), 75):
            with WRITE_LOCK:
                writes, ack, warn_rows, normal_rows, excluded = [], [], [], [], []
                batch = _active_rows(group_keys[start : start + 75])
                for entry in batch:
                    sid, oid = entry["store_id"], entry["order_id"]
                    if entry.get("purchase_blocked"):
                        continue
                    key = sheet.row_key(sid, entry["store_name"], oid)
                    # A replacement workbook need not contain pre-start orders.
                    # Still read their costs when the original rows exist.
                    if (key not in remote and key not in duplicates
                            and (entry["is_canceled"] or (cutoff and entry["created_at"] < cutoff))):
                        excluded.append((sid, oid))
                        continue
                    if key in duplicates or key not in remote:
                        msg = "采购表中已有订单重复或与本店订单信息不符" if key in duplicates else "采购表中找不到已导出订单"
                        orders._issue_summary(result, sid, "成本回读", oid, msg)
                        continue
                    row, cells = remote[key]
                    cost, invalid = _sheet_cost(cells["cost"])
                    changed = {}
                    local_price = entry["seller_price"]
                    sheet_price = _cell(cells["seller_price"])
                    if local_price is not None and not _same(sheet_price, float(local_price)):
                        changed["seller_price"] = float(local_price)
                    if not _same(_cell(cells["threshold"]), float(threshold)):
                        changed["threshold"] = float(threshold)
                    wh_label = _warehouse_label(wh_names, entry)
                    if wh_label and not _same(_cell(cells["warehouse"]), wh_label):
                        changed["warehouse"] = wh_label
                    art = str(entry.get("article") or "").strip()
                    sheet_url = _purchase_link(cells.get("purchase_url"))
                    if not entry.get("purchase") and not sheet_url and art and (sid, art) in link_map:
                        changed["purchase_url"] = link_map[(sid, art)]
                    effective_price = local_price if local_price is not None else sheet_price
                    expected = orders.cost_state(
                        "无效" if invalid else cost, effective_price, threshold
                    )
                    if not _same(_cell(cells["ratio"]), expected["ratio"]):
                        changed.update(_formula_cells(sheet, row))
                    if changed:
                        writes.extend(sheet.write_row(row, changed))
                    is_warn = int(expected["warning"] == "预警")
                    was_warn = int(bool(entry.get("sheet_warned")))
                    if is_warn and not was_warn:
                        warn_rows.append(row)
                    elif not is_warn and was_warn:
                        normal_rows.append(row)
                    ack.append((cost, invalid, is_warn, sid, oid, True, _receipt_number(sheet, cells)))
                if writes:
                    sheet.put(writes)
                if warn_rows or normal_rows:
                    sheet.set_row_styles(warn_rows, normal_rows)
                with orders.database() as conn:
                    _store_ack(conn, ack)
                    conn.executemany(
                        """DELETE FROM order_sync_issues WHERE store_id=? AND stage='成本回读'
                           AND item=? AND message='采购表中找不到已导出订单'""", excluded)
                    # An unambiguous, matched row also resolves a prior identity
                    # error on export. Do not clear unrelated import failures.
                    conn.executemany(
                        """DELETE FROM order_sync_issues WHERE store_id=? AND item=? AND
                           (stage='成本回读' OR (stage='飞书订单' AND message=?))""",
                        [(r[3], r[4], ROW_MISMATCH) for r in ack],
                    )
                result["costs_read"] += len(ack)
                _sync_purchases(sheet, batch, remote, ack, result)

    _visit_books(buckets, result, "成本回读", process, existing_only=True)


def _matches_order(entry, cells, *, check_article):
    from feishu_order_sort import order_time

    stamp = _cell(cells.get("created_at"))
    evidence = False
    if stamp not in (None, ""):
        physical = order_time(stamp)
        if physical is None or physical != order_time(entry["created_at"]):
            return False
        evidence = True
    for field in (("nm_id","article") if check_article else ("nm_id",)):
        value = str(_cell(cells.get(field)) or "").strip()
        if value:
            if value != str(entry.get(field) or "").strip():
                return False
            evidence = True
    return evidence


def _ambiguous_sheet_orders(sheet, pending, remote, duplicates, *, check_article):
    """The human-readable shop name is only usable when it identifies exactly one real order."""
    from collections import defaultdict

    observed = defaultdict(set)
    for key in remote:
        observed[key[1]].add(key)
    blocked = set(duplicates)
    ids = sorted({e["order_id"] for e in pending})
    for entry in pending:
        key = sheet.row_key(entry["store_id"], entry["store_name"], entry["order_id"])
        if key in remote and not _matches_order(entry,remote[key][1],check_article=check_article):
            blocked.add(key)
    with orders.database() as db:
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            known = defaultdict(list)
            marks = ",".join("?" for _ in chunk)
            if "store_id" not in sheet.mapping:
                blocked.update(map(tuple, db.execute("SELECT store_name,order_id FROM wb_orders WHERE order_id IN ("
                    + marks + ") GROUP BY store_name,order_id HAVING COUNT(*)>1", chunk)))
            rows = db.execute("""SELECT o.store_id,o.store_name,o.order_id,o.article,o.nm_id,o.created_at
                 FROM wb_orders o JOIN stores s ON s.id=o.store_id
                 WHERE s.removed_at IS NULL AND s.sandbox=0 AND s.owner_agent_id IS ? AND s.store_group=?
                 AND o.order_id IN (""" + marks + ")",
                 (sheet.agent_id, sheet.group, *chunk))
            for row in rows:
                known[sheet.row_key(*row[:3])].append(row)
            for key, records in known.items():
                if len(records) != 1 or key[1] in sheet.incomplete_order_ids:
                    blocked.add(key)
                    continue
                for other in observed[key[1]] - {key}:
                    found = known.get(other)
                    if len(found or ()) != 1 or other in duplicates:
                        blocked.add(key)
                        break
                    if key in remote:
                        continue
                    cells = remote[other][1]
                    expected = (*found[0][3:5], found[0][5].replace("T", " ")[:19])
                    if expected != tuple(str(_cell(cells.get(k)) or "").strip() for k in ("article","nm_id","created_at")):
                        blocked.add(key)
                        break
    return blocked


def export_orders(result, store_id=None, store_ids=None, since_created=None, *,
                  business_day=None, missing_only=False, order_keys=None, reconcile=False, agent_id=...):
    filters = ["s.sandbox=0", "s.removed_at IS NULL", "(o.sheet_managed=1 OR o.is_canceled=0)"]
    args = []
    if store_ids is not None:
        args = list(map(str, store_ids))
        if not args:
            return
        filters.append("store_id IN (" + ",".join("?" for _ in args) + ")")
    elif store_id not in (None, ""):
        filters.append("store_id=?")
        args.append(str(store_id))
    if missing_only and (not args or not business_day):
        raise ValueError("定向补写必须指定店铺和北京日期。")
    if reconcile:
        filters.append("o.is_canceled=0")
    if agent_id is not ...:
        filters.append("s.owner_agent_id IS ?")
        args.append(agent_id)
    if business_day is not None:
        day = date.fromisoformat(business_day)
        filters.extend(["o.created_at>=?", "o.created_at<?", "o.is_canceled=0"])
        args.extend([day.isoformat(), (day + timedelta(days=1)).isoformat()])
    wanted = None if order_keys is None else {(str(sid),str(oid)) for sid,oid in order_keys}
    where = " WHERE " + " AND ".join(filters)
    with orders.database() as conn:
        raw_pending = [
            dict(x)
            for x in conn.execute(
                "SELECT o.*,s.connection_version,s.store_group,s.owner_agent_id FROM wb_orders o JOIN stores s ON s.id=o.store_id"
                + where + " ORDER BY o.created_at,o.store_id,o.order_id",
                args,
            )
        ]
    if not raw_pending:
        return
    buckets = {}
    group_cutoffs = {}
    monthly = {}
    for entry in raw_pending:
        if wanted is not None and (entry["store_id"],entry["order_id"]) not in wanted:
            continue
        aid = entry.get("owner_agent_id")
        group = "old" if entry.get("store_group") == "old" else "new"
        if (aid, group) not in group_cutoffs:
            group_cutoffs[(aid, group)] = _effective_cutoff(group, since_created, agent_id=aid)
        cutoff = group_cutoffs[(aid, group)]
        if cutoff is not None and (reconcile or not entry["sheet_managed"]) and entry["created_at"] < cutoff:
            continue
        if aid not in monthly:
            monthly[aid] = is_monthly_mode(agent_id=aid)
        month = _entry_month(entry, monthly[aid])
        buckets.setdefault((aid, group, month), []).append(entry)
    if not buckets:
        return
    all_entries = [e for items in buckets.values() for e in items]
    wh_names = _warehouse_map(all_entries)
    link_map = orders.purchase_link_map(sorted({str(e["store_id"]) for e in all_entries}))
    image_cache = {}

    def process(sheet, pending, aid, group):
        from feishu_order_sort import sort_orders

        threshold = orders.current_threshold(agent_id=aid)
        cutoff = group_cutoffs[(aid, group)]
        if not missing_only:
            sheet.ensure_ratio_cf(threshold)
        snapshot = sheet.table()
        active_pending = _active_rows(pending)
        if missing_only and len(active_pending) != len(pending):
            raise FeishuError("定向补录的店铺接入信息已变更，请重新核对。")
        pending = active_pending
        if not pending:
            return
        remote, last, duplicates = _settled_table(sheet, snapshot)
        blocked = _ambiguous_sheet_orders(sheet, pending, remote, duplicates, check_article=missing_only or reconcile)
        if sheet.header_fixes and not missing_only:
            with WRITE_LOCK:
                if not _active_rows(pending):
                    return
                sheet.repair_headers(remote, blocked)
        _load_purchases(sheet, pending)
        slots, anchors, reservation = {}, {}, None
        if missing_only:
            with WRITE_LOCK:
                active_pending = _active_rows(pending)
                if len(active_pending) != len(pending):
                    raise FeishuError("定向补录的店铺接入信息已变更，请重新核对。")
                eligible = [e for e in pending if sheet.row_key(e["store_id"],e["store_name"],e["order_id"]) not in blocked]
                slots, anchors, reservation = _repair_gap(sheet, business_day, eligible, remote, blocked)
        else:
            with orders.database() as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='feishu_repair_gaps'").fetchone():
                    for (scope,) in db.execute("SELECT scope FROM feishu_repair_gaps"):
                        if json.loads(scope)[:4] == [aid,group,sheet.doc,sheet.id]:
                            raise FeishuError("当前工作表仍有定向补录的预留行，须先完成该批再排序。")
        occupied_ids = {oid for _,oid in remote} if missing_only else set()
        verified = set()
        if reconcile:
            absent = [entry for entry in pending
                      if (key := sheet.row_key(entry["store_id"],entry["store_name"],entry["order_id"])) not in remote
                      and key not in blocked and key[1] != sheet.damaged_order_header]
            verified = orders.verified_missing_orders(absent, result)
        # Learn any buyer-entered purchase links from existing rows first (chronological order).
        learned = []
        for entry in ([] if missing_only else pending):
            sid, oid = entry["store_id"], entry["order_id"]
            art = str(entry.get("article") or "").strip()
            if not art or entry.get("purchase") or entry.get("purchase_blocked"):
                continue
            key = sheet.row_key(sid, entry["store_name"], oid)
            if key in blocked or key not in remote:
                continue
            _, cells = remote[key]
            sheet_url = _purchase_link(cells.get("purchase_url"))
            if sheet_url and link_map.get((sid, art)) != sheet_url:
                link_map[(sid, art)] = sheet_url
                learned.append((sid, art, sheet_url, "feishu"))
        if learned:
            orders.save_purchase_links(learned, overwrite=True)
        # Finish one bounded batch at a time. On retry, locate real rows again by both keys.
        images = []
        for start in range(0, len(pending), 75):
            with WRITE_LOCK:
                spans, ack, warn_rows, normal_rows = [], [], [], []
                added_keys = {}
                snapshot_updates = {}
                pending_price_rows = {}
                batch = _active_rows(pending[start : start + 75])
                for entry in batch:
                    sid, oid = entry["store_id"], entry["order_id"]
                    if entry.get("purchase_blocked"):
                        continue
                    key = sheet.row_key(sid, entry["store_name"], oid)
                    if key in blocked:
                        orders._issue_summary(
                            result, sid, "飞书订单", oid, ROW_MISMATCH
                        )
                        continue
                    existing = remote.get(key)
                    if not existing and (oid in sheet.incomplete_order_ids or oid in occupied_ids):
                        orders._issue_summary(result, sid, "飞书订单", oid, "同一订单编号已出现在其他或空白店铺行，未重复补写")
                        continue
                    if not existing and oid == sheet.damaged_order_header:
                        orders._issue_summary(result, sid, "飞书订单", oid, "订单编号单独出现在 A1 表头中，已跳过补写")
                        continue
                    if not existing and (entry["is_canceled"] or (cutoff and entry["created_at"] < cutoff)):
                        continue
                    if reconcile and not existing and (sid,oid) not in verified:
                        continue
                    if existing:
                        row, cells = existing
                        cost, invalid = _sheet_cost(cells["cost"])
                        if missing_only or reconcile:
                            # Existing procurement values belong to the buyer. A known price can fill a blank.
                            if reconcile and entry["seller_price"] is not None and cells["seller_price"] in (None,"",[]):
                                pending_price_rows[row] = (key,entry)
                            ack.append((cost, invalid, int(bool(entry["sheet_warned"])), sid, oid, True,
                                        _receipt_number(sheet, cells)))
                            if entry["image_url"] and cells.get("image") in (None,"",[]):
                                images.append((row,entry))
                            continue
                    else:
                        if slots:
                            row = slots[key]
                        else:
                            last += 1
                            row = last
                        cells = {}
                        cost, invalid = entry["cost"], entry["cost_invalid"]
                    business = {
                        k: entry[k]
                        for k in (
                            "store_name",
                            "order_id",
                            "created_at",
                            "nm_id",
                            "article",
                            "seller_price",
                            "order_amount",
                        )
                    }
                    if "store_id" in sheet.mapping:
                        business["store_id"] = entry["store_id"]
                    business["created_at"] = entry["created_at"].replace("T", " ")[:19]
                    business["warehouse"] = _warehouse_label(wh_names, entry)
                    for k in ("seller_price", "order_amount"):
                        business[k] = float(business[k]) if business[k] is not None else ""
                    business["threshold"] = float(threshold)
                    changed = {k: v for k, v in business.items() if not existing or not _same(_cell(cells[k]), v)}
                    if not existing and cost is not None:
                        changed["cost"] = float(cost)
                    art = str(entry.get("article") or "").strip()
                    existing_url = _purchase_link(cells.get("purchase_url")) if existing else ""
                    if not entry.get("purchase") and not existing_url and art and (sid, art) in link_map:
                        changed["purchase_url"] = link_map[(sid, art)]
                    expected = orders.cost_state("无效" if invalid else cost, entry["seller_price"], threshold)
                    if not existing or not _same(_cell(cells["ratio"]), expected["ratio"]):
                        changed.update(_formula_cells(sheet, row))
                    if existing:
                        spans.extend(sheet.write_row(row, changed))
                    else:
                        # Both identifiers must reach Feishu in the same range, even after users reorder headers.
                        sheet_values = [None] * (1 + max(sheet.mapping.values()))
                        for field, value in changed.items():
                            sheet_values[sheet.mapping[field]] = value
                        spans.append(("A{}:{}{}".format(row, col(len(sheet_values) - 1), row), sheet_values))
                        added_keys[row] = key
                    snapshot_updates[key] = row, {**cells, **changed}
                    is_warn = int(expected["warning"] == "预警")
                    was_warn = int(bool(entry.get("sheet_warned"))) if existing else 0
                    if is_warn and not was_warn:
                        warn_rows.append(row)
                    elif not is_warn and was_warn:
                        normal_rows.append(row)
                    ack.append((cost, invalid, is_warn, sid, oid, bool(existing), _receipt_number(sheet, cells)))
                    if entry["image_url"] and not _has_image(cells.get("image")):
                        images.append((row, entry))
                sheet.grow(last)
                if added_keys:
                    if anchors:
                        sheet.confirm_order_rows(anchors)
                    sheet.check_empty_rows(added_keys)
                if pending_price_rows:
                    spans.extend(sheet.fillable_prices(pending_price_rows))
                if spans:
                    sheet.put(spans)
                if added_keys:
                    sheet.confirm_order_rows(added_keys)
                remote.update(snapshot_updates)
                if warn_rows or normal_rows:
                    sheet.set_row_styles(warn_rows, normal_rows)
                with orders.database() as conn:
                    _store_ack(conn, ack, exported=True)
                    conn.executemany(
                        "DELETE FROM order_sync_issues WHERE store_id=? AND stage='飞书订单' AND item=?",
                        [(r[3], r[4]) for r in ack],
                    )
                existing_rows = sum(x[5] for x in ack)
                result["inserted"] = result.get("inserted", 0) + len(ack) - existing_rows
                result["exported"] += len(ack)
                result["costs_read"] += existing_rows
                _sync_purchases(sheet, batch, remote, [r for r in ack if not r[5]] if missing_only else ack, result)
        if reservation:
            with WRITE_LOCK:
                sheet.confirm_order_rows(anchors)
                sheet.confirm_order_rows({pos:key for key,pos in slots.items()})
                with orders.database() as db:
                    db.execute("DELETE FROM feishu_repair_gaps WHERE scope=?", (reservation,))

        positions = {}
        if not missing_only and _active_rows(pending):
            sorted_rows = sort_orders(sheet, remote, blocked, agent_id=aid, group=group)
            result["moved"] = result.get("moved", 0) + sorted_rows["moved"]
            result["operations"] = result.get("operations", 0) + sorted_rows.get("operations", 0)
            result["blocked"] = result.get("blocked", 0) + sorted_rows.get("blocked", 0)
            result["remaining"] = result.get("remaining", False) or bool(sorted_rows.get("remaining"))
            positions = sorted_rows["positions"]
        for row, entry in images:
            sid, oid, url = entry["store_id"], entry["order_id"], entry["image_url"]
            try:
                if url not in image_cache:
                    if len(image_cache) >= 12:
                        image_cache.clear()
                    image_cache[url] = image_bytes(url)
                raw, ext = image_cache[url]
                with WRITE_LOCK:
                    key = sheet.row_key(sid,entry["store_name"],oid)
                    row = positions.get(key, row)
                    if _active_rows([entry]) and sheet.image_slot(row,key):
                        sheet.write_image(row, raw, ext)
                        result["images"] += 1
                        orders.resolve_issue(sid, "飞书主图", oid)
            except Exception as exc:
                orders._issue_summary(result, sid, "飞书主图", oid, exc)

    _visit_books(buckets, result, "飞书同步", process, existing_only=missing_only)
