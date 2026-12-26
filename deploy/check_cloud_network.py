#!/usr/bin/env python3
"""Alibaba Cloud Linux pre-flight check for WB Desk."""

import os
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import shared
import wb_pdf


ENDPOINTS = (
    ("WB Common", "https://common-api.wildberries.cn/ping"),
    ("WB Content", "https://content-api.wildberries.cn/ping"),
    ("WB Feedback", "https://feedbacks-api.wildberries.cn/ping"),
    ("WB Marketplace", "https://marketplace-api.wildberries.cn/ping"),
    ("WB Prices", "https://discounts-prices-api.wildberries.cn/ping"),
    ("WB 图片 CDN", "https://basket-01.wbbasket.ru/"),
    ("飞书开放平台", "https://open.feishu.cn/"),
)


def main():
    print("Python:", sys.version.split()[0], "| OS:", os.name, "| SQLite:", sqlite3.sqlite_version)
    with tempfile.TemporaryDirectory() as tmp:
        old_data = shared.DATA
        shared.DATA = Path(tmp)
        try:
            enc = shared.protect_text("test-token-123")
            dec = shared.reveal_text(enc)
            assert dec == "test-token-123"
            print("[OK] 凭据跨平台加密自检通过 (prefix=%r)" % enc[:6])
        finally:
            shared.DATA = old_data

    try:
        pdf = wb_pdf.reply_pdf("TEST-01", 123456, "测试店铺", "Здравствуйте!\n中文测试申诉正文。")
        print("[OK] 侵权申诉 PDF 生成通过 (%d bytes)" % len(pdf))
    except Exception as exc:
        print("[WARN] PDF 字体检查失败:", exc)

    decoders = []
    for mod in ("cv2", "PIL"):
        try:
            __import__(mod)
            decoders.append(mod)
        except ImportError:
            pass
    for cmd in ("ffmpeg",):
        if shutil.which(cmd):
            decoders.append(cmd)
    print("[INFO] WebP 备用解码器:", ", ".join(decoders) if decoders else "未安装（大多数商品可自动拉取 JPG，建议安装 pip3 install pillow）")

    print("\n--- 出海接口与飞书连通性测试 ---")
    for name, url in ENDPOINTS:
        t0 = time.monotonic()
        try:
            req = Request(url, headers={"User-Agent": "WB-Desk-Preflight/1"})
            with urlopen(req, timeout=8) as res:
                ms = int((time.monotonic() - t0) * 1000)
                print(f"[OK]   {name:<16} HTTP {res.status} ({ms} ms)")
        except HTTPError as exc:
            ms = int((time.monotonic() - t0) * 1000)
            # /ping or CDN root may return 401/403/404 when reachable without API token
            print(f"[OK]   {name:<16} 可达 HTTP {exc.code} ({ms} ms)")
        except (URLError, TimeoutError, OSError) as exc:
            ms = int((time.monotonic() - t0) * 1000)
            print(f"[FAIL] {name:<16} 超时或不可达 ({ms} ms): {exc}")


if __name__ == "__main__":
    main()
