"""Feishu Sheets integration. Existing procurement cells belong to the buyer."""

import base64
import io
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import quote, urlsplit, urlunsplit

import orders_sync as orders
import shared

# A deletion waits only for a started sheet write, not an entire WB order sync.
WRITE_LOCK = threading.RLock()
TITLE = "WB FBS 采购订单"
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
            if not direct and not urllib.request.getproxies():
                raise
    raise last_err


class SheetClient:
    def __init__(self, agent_id=None):
        self.token = ""
        self.agent_id = agent_id
        app, secret = shared.feishu_credentials(agent_id=agent_id)
        if not app or not secret:
            raise FeishuError("尚未配置飞书 App ID 和 App Secret")
        auth = self.request(
            "/open-apis/auth/v3/tenant_access_token/internal", "POST", {"app_id": app, "app_secret": secret}
        )
        self.token = auth["tenant_access_token"]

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
                if exc.code == 429 and not attempt:
                    delay = exc.headers.get("Retry-After", "1")
                    if delay.isdigit() and 0 < int(delay) <= 12:
                        time.sleep(int(delay))
                        continue
                try:
                    code = json.loads(exc.read(8192)).get("code", "")
                except (ValueError, AttributeError):
                    code = ""
                raise FeishuError(
                    "飞书 HTTP {}，错误码 {}{}".format(
                        exc.code,
                        code,
                        "，请检查应用身份电子表格权限及文档编辑授权" if exc.code in (400, 403) else "",
                    )
                ) from None
            except (urllib.error.URLError, OSError, ValueError):
                raise FeishuError("飞书连接或响应异常，下次同步将重新核对表格") from None
            if result.get("code") != 0:
                raise FeishuError("飞书业务错误 {}，请检查表格授权及配置".format(result.get("code")))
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

    def read(self, span):
        data = self.api.request(
            self.base
            + "/values/"
            + quote(self.id + "!" + span, safe="!:")
            + "?valueRenderOption=UnformattedValue"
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
        labels = [str(_cell(v) or "").strip() for v in (first[0] if first else [])]
        if not any(labels):
            if self.existing_only:
                raise FeishuError("采购工作表缺少已导出的表头，请核对配置")
            # A blank first row can sit above existing work. Never initialise over that layout.
            for start in range(2, self.rows + 1, 250):
                block = self.read("A{}:{}{}".format(start, col(width - 1), min(self.rows, start + 249)))
                if any(any(v is not None and v != "" for v in row) for row in block):
                    raise FeishuError("目标工作表已有内容且无采购表头，请使用独立空白页")
            labels = [title for _, title in FIELDS]
            self.put([("A1:" + col(len(labels) - 1) + "1", labels)])
        for _, title in FIELDS:
            if labels.count(title) != 1:
                raise FeishuError("目标表须为独立空白页或包含唯一采购列「{}」".format(title))
        mapping = {key: labels.index(title) for key, title in FIELDS}
        if labels.count("店铺标识") == 1:
            mapping["store_id"] = labels.index("店铺标识")
        return mapping

    def row_key(self, sid, store_name, order_id):
        if "store_id" in self.mapping:
            return (str(sid or "").strip(), str(order_id or "").strip())
        return (str(store_name or "").strip(), str(order_id or "").strip())

    def table(self):
        records, occupied, dup = {}, 1, set()
        end = col(min(self.cols, 200) - 1)
        use_sid = "store_id" in self.mapping
        for start in range(2, self.rows + 1, 350):
            block = self.read("A{}:{}{}".format(start, end, min(self.rows, start + 349)))
            for i, cells in enumerate(block, start):
                if not any(v is not None and v != "" for v in cells):
                    continue
                occupied = max(occupied, i)
                fields = {key: (cells[n] if n < len(cells) else None) for key, n in self.mapping.items()}
                store_val = str(_cell(fields["store_id" if use_sid else "store_name"]) or "").strip()
                oid_val = str(_cell(fields["order_id"]) or "").strip()
                k = (store_val, oid_val)
                if not store_val or not oid_val:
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
        last_col = col(max(self.mapping.values()))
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


def _active_rows(rows):
    """Discard rows fetched under a disconnected or superseded shop connection."""
    with orders.database() as conn:
        current = dict(
            conn.execute("SELECT id,connection_version FROM stores WHERE sandbox=0 AND removed_at IS NULL")
        )
    return [r for r in rows if current.get(r["store_id"]) == r["connection_version"]]


def _entry_month(entry, agent_id=None):
    if not is_monthly_mode(agent_id=agent_id):
        return None
    ym = str(entry.get("created_at") or "")[:7]
    return ym if re.fullmatch(r"\d{4}-\d{2}", ym) else orders.datetime.now(orders.BJ).strftime("%Y-%m")


def _effective_cutoff(group, since_created, agent_id=None):
    cutoffs = []
    if since_created is not None:
        cutoffs.append(orders._timestamp(since_created).astimezone(orders.BJ).isoformat(timespec="milliseconds"))
    group_since = book_config(group, agent_id=agent_id)["since"]
    if group_since:
        raw = group_since if "T" in group_since else group_since + "T00:00:00+08:00"
        cutoffs.append(orders._timestamp(raw).astimezone(orders.BJ).isoformat(timespec="milliseconds"))
    return max(cutoffs) if cutoffs else None


def read_costs(result, store_ids=None):
    args = () if store_ids is None else tuple(map(str, store_ids))
    if store_ids is not None and not args:
        return
    query = """SELECT o.store_id,o.store_name,o.order_id,o.article,o.seller_price,o.warehouse_id,o.sheet_warned,o.created_at,s.connection_version,s.store_group,s.owner_agent_id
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
    for entry in keys:
        aid = entry.get("owner_agent_id")
        group = "old" if entry.get("store_group") == "old" else "new"
        month = _entry_month(entry, agent_id=aid)
        buckets.setdefault((aid, group, month), []).append(entry)
    clients = {}
    doc_cache, tabs_cache = {}, {}
    for (aid, group, month), group_keys in sorted(
        buckets.items(), key=lambda kv: (kv[0][0] or 0, kv[0][1], kv[0][2] or "")
    ):
        cfg = book_config(group, agent_id=aid)
        if not cfg["url"]:
            orders._issue_summary(
                result, "", "成本回读", group, "尚未配置{}的飞书电子表格链接".format(cfg["label"])
            )
            continue
        if aid not in clients:
            clients[aid] = SheetClient() if aid is None else SheetClient(agent_id=aid)
        client = clients[aid]
        threshold = orders.current_threshold(agent_id=aid)
        sheet = BusinessSheet(
            client, existing_only=True, group=group, month=month, doc_cache=doc_cache, tabs_cache=tabs_cache, agent_id=aid
        )
        sheet.ensure_ratio_cf(threshold)
        remote, _, duplicates = sheet.table()
        # First learn any buyer-filled purchase_url in chronological order so newer edits win,
        # and so repeat orders in the same sheet immediately benefit in the pass below.
        learned = []
        for entry in group_keys:
            sid, oid = entry["store_id"], entry["order_id"]
            art = str(entry.get("article") or "").strip()
            if not art:
                continue
            key = sheet.row_key(sid, entry["store_name"], oid)
            if key in duplicates or key not in remote:
                continue
            _, cells = remote[key]
            sheet_url = str(_cell(cells.get("purchase_url")) or "").strip()
            if sheet_url and link_map.get((sid, art)) != sheet_url:
                link_map[(sid, art)] = sheet_url
                learned.append((sid, art, sheet_url, "feishu"))
        if learned:
            orders.save_purchase_links(learned, overwrite=True)
        for start in range(0, len(group_keys), 75):
            with WRITE_LOCK:
                writes, ack, warn_rows, normal_rows = [], [], [], []
                for entry in _active_rows(group_keys[start : start + 75]):
                    sid, oid = entry["store_id"], entry["order_id"]
                    key = sheet.row_key(sid, entry["store_name"], oid)
                    if key in duplicates or key not in remote:
                        msg = "已导出订单在采购表出现重复行" if key in duplicates else "采购表中找不到已导出订单"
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
                    sheet_url = str(_cell(cells.get("purchase_url")) or "").strip()
                    if not sheet_url and art and (sid, art) in link_map:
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
                    ack.append((cost, invalid, is_warn, sid, oid))
                if writes:
                    sheet.put(writes)
                if warn_rows or normal_rows:
                    sheet.set_row_styles(warn_rows, normal_rows)
                # The spreadsheet is authoritative for procurement, including explicit removal of a cost.
                with orders.database() as conn:
                    conn.executemany(
                        "UPDATE wb_orders SET cost=?,cost_invalid=?,sheet_warned=? WHERE store_id=? AND order_id=? AND sheet_managed=1",
                        ack,
                    )
                    conn.executemany(
                        "DELETE FROM order_sync_issues WHERE store_id=? AND stage='成本回读' AND item=?",
                        [(r[3], r[4]) for r in ack],
                    )
                result["costs_read"] += len(ack)


def export_orders(result, store_id=None, store_ids=None, since_created=None):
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
    for entry in raw_pending:
        aid = entry.get("owner_agent_id")
        group = "old" if entry.get("store_group") == "old" else "new"
        if (aid, group) not in group_cutoffs:
            group_cutoffs[(aid, group)] = _effective_cutoff(group, since_created, agent_id=aid)
        cutoff = group_cutoffs[(aid, group)]
        if cutoff is not None and not entry["sheet_managed"] and entry["created_at"] < cutoff:
            continue
        month = _entry_month(entry, agent_id=aid)
        buckets.setdefault((aid, group, month), []).append(entry)
    if not buckets:
        return
    all_entries = [e for items in buckets.values() for e in items]
    wh_names = _warehouse_map(all_entries)
    link_map = orders.purchase_link_map(sorted({str(e["store_id"]) for e in all_entries}))
    clients = {}
    doc_cache, tabs_cache = {}, {}
    image_cache = {}
    for (aid, group, month), pending in sorted(
        buckets.items(), key=lambda kv: (kv[0][0] or 0, kv[0][1], kv[0][2] or "")
    ):
        cfg = book_config(group, agent_id=aid)
        if not cfg["url"]:
            orders._issue_summary(
                result, "", "飞书同步", group, "尚未配置{}的飞书电子表格链接".format(cfg["label"])
            )
            continue
        if aid not in clients:
            clients[aid] = SheetClient() if aid is None else SheetClient(agent_id=aid)
        client = clients[aid]
        threshold = orders.current_threshold(agent_id=aid)
        cutoff = group_cutoffs[(aid, group)]
        sheet = BusinessSheet(
            client, group=group, month=month, doc_cache=doc_cache, tabs_cache=tabs_cache, agent_id=aid
        )
        sheet.ensure_ratio_cf(threshold)
        remote, last, duplicates = sheet.table()
        # Learn any buyer-entered purchase links from existing rows first (chronological order).
        learned = []
        for entry in pending:
            sid, oid = entry["store_id"], entry["order_id"]
            art = str(entry.get("article") or "").strip()
            if not art:
                continue
            key = sheet.row_key(sid, entry["store_name"], oid)
            if key in duplicates or key not in remote:
                continue
            _, cells = remote[key]
            sheet_url = str(_cell(cells.get("purchase_url")) or "").strip()
            if sheet_url and link_map.get((sid, art)) != sheet_url:
                link_map[(sid, art)] = sheet_url
                learned.append((sid, art, sheet_url, "feishu"))
        if learned:
            orders.save_purchase_links(learned, overwrite=True)
        # Finish one bounded batch at a time. On retry, locate real rows again by both keys.
        for start in range(0, len(pending), 75):
            with WRITE_LOCK:
                spans, ack, images, warn_rows, normal_rows = [], [], [], [], []
                for entry in _active_rows(pending[start : start + 75]):
                    sid, oid = entry["store_id"], entry["order_id"]
                    key = sheet.row_key(sid, entry["store_name"], oid)
                    if key in duplicates:
                        orders._issue_summary(
                            result, sid, "飞书订单", oid, "目标表出现重复的店铺和订单编号，请修正后重试"
                        )
                        continue
                    existing = remote.get(key)
                    if not existing and cutoff is not None and entry["created_at"] < cutoff:
                        continue
                    if existing:
                        row, cells = existing
                        cost, invalid = _sheet_cost(cells["cost"])
                    else:
                        last += 1
                        row, cells = last, {}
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
                    existing_url = str(_cell(cells.get("purchase_url")) or "").strip() if existing else ""
                    if not existing_url and art and (sid, art) in link_map:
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
                    is_warn = int(expected["warning"] == "预警")
                    was_warn = int(bool(entry.get("sheet_warned"))) if existing else 0
                    if is_warn and not was_warn:
                        warn_rows.append(row)
                    elif not is_warn and was_warn:
                        normal_rows.append(row)
                    ack.append((cost, invalid, is_warn, sid, oid, bool(existing)))
                    if entry["image_url"] and not _has_image(cells.get("image")):
                        images.append((row, entry))
                sheet.grow(last)
                if spans:
                    sheet.put(spans)
                if warn_rows or normal_rows:
                    sheet.set_row_styles(warn_rows, normal_rows)
                with orders.database() as conn:
                    conn.executemany(
                        "UPDATE wb_orders SET cost=?,cost_invalid=?,sheet_warned=?,sheet_managed=1 WHERE store_id=? AND order_id=?",
                        [r[:5] for r in ack],
                    )
                    conn.executemany(
                        "DELETE FROM order_sync_issues WHERE store_id=? AND stage='飞书订单' AND item=?",
                        [(r[3], r[4]) for r in ack],
                    )
                existing_rows = sum(x[-1] for x in ack)
                result["inserted"] = result.get("inserted", 0) + len(ack) - existing_rows
                result["exported"] += len(ack)
                result["costs_read"] += existing_rows
            for row, entry in images:
                sid, oid, url = entry["store_id"], entry["order_id"], entry["image_url"]
                try:
                    if url not in image_cache:
                        if len(image_cache) >= 12:
                            image_cache.clear()
                        image_cache[url] = image_bytes(url)
                    raw, ext = image_cache[url]
                    with WRITE_LOCK:
                        if _active_rows([entry]):
                            sheet.write_image(row, raw, ext)
                            result["images"] += 1
                            orders.resolve_issue(sid, "飞书主图", oid)
                except Exception as exc:
                    orders._issue_summary(result, sid, "飞书主图", oid, exc)
