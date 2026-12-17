"""WB list thumbnails and on-demand previews, stored separately from business data."""

import hashlib
import io
import json
import re
import sqlite3
import threading
import time
from concurrent.futures import Future
from contextlib import closing
from urllib.error import HTTPError
from urllib.request import Request

import orders_feishu
import shared
from catalog_cache import RETENTION


_pending = {}
_lock = threading.Lock()
_variant_path = re.compile(r"(/images/)(?:tm|big|hq|square|c\d+x\d+)(/[^/]+)$")


def _db():
    return sqlite3.connect(str(shared.DATA / "wb-images.sqlite3"), timeout=20)


def init():
    with closing(_db()) as db, db:
        db.execute("PRAGMA auto_vacuum=FULL")
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("""CREATE TABLE IF NOT EXISTS images
            (key TEXT PRIMARY KEY, fetched INTEGER NOT NULL, mime TEXT NOT NULL,
             etag TEXT NOT NULL, body BLOB NOT NULL)""")
        db.execute("CREATE INDEX IF NOT EXISTS images_age ON images(fetched)")


def cleanup():
    with closing(_db()) as db:
        cutoff = int(time.time()) - RETENTION
        while True:
            with db:
                deleted = db.execute("""DELETE FROM images WHERE rowid IN
                    (SELECT rowid FROM images WHERE fetched<=? LIMIT 128)""", (cutoff,)).rowcount
            if deleted < 128:
                break


def card_photo(store_id, nm):
    with closing(shared.db()) as db:
        row = db.execute("SELECT payload FROM catalog_cards WHERE store_id=? AND nm=? AND observed>?",
                         (store_id, nm, int(time.time()) - RETENTION)).fetchone()
    photos = json.loads(row[0]).get("photos") if row else None
    return photos[0] if photos and isinstance(photos[0], dict) else {}


def _sources(photo, original, size):
    if size not in ("thumb", "full"):
        raise ValueError("图片尺寸无效。")
    keys = ("tm", "c246x328") if size == "thumb" else ("big", "c516x688", "hq")
    original = original or next((photo[k] for k in ("big", "c516x688", "c246x328", "tm", "hq", "square") if photo.get(k)), "")
    if not original:
        raise ValueError("该商品暂无主图。")
    u = orders_feishu._safe_cdn(original)
    candidates = []
    for key in keys:
        url = photo.get(key)
        if not url and _variant_path.search(u.path):
            path = _variant_path.sub(lambda m: m[1] + key + m[2], u.path)
            url = u._replace(path=path).geturl()
        if url:
            candidates.append((url, False))
    if original not in {url for url, _ in candidates}:
        candidates.append((original, size == "thumb"))
    return list(dict.fromkeys(candidates))


def _mime(raw):
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    for signature, mime in ((b"\xff\xd8\xff", "image/jpeg"), (b"\x89PNG\r\n\x1a\n", "image/png"), (b"GIF8", "image/gif")):
        if raw.startswith(signature):
            return mime
    raise ValueError("商品主图格式无法显示。")


def _small_jpeg(raw):
    # Older links can lack any small WB rendition. Use the installed image decoder.
    try:
        from PIL import Image
    except ImportError:
        import cv2
        import numpy

        image = cv2.imdecode(numpy.frombuffer(raw, dtype=numpy.uint8), cv2.IMREAD_REDUCED_COLOR_2)
        if image is None or image.shape[0] * image.shape[1] > 20000000:
            raise ValueError("无法生成商品缩略图。")
        h, w = image.shape[:2]
        ratio = min(160 / w, 208 / h, 1)
        image = cv2.resize(image, (max(1, round(w * ratio)), max(1, round(h * ratio))), interpolation=cv2.INTER_AREA)
        ok, encoded = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 82])
        if not ok:
            raise ValueError("无法生成商品缩略图。")
        return encoded.tobytes()
    with Image.open(io.BytesIO(raw)) as image:
        if image.width * image.height > 20000000:
            raise ValueError("图片尺寸过大。")
        image.thumbnail((160, 208))
        out = io.BytesIO()
        image.convert("RGB").save(out, "JPEG", quality=82)
        return out.getvalue()


def _download(candidates):
    for i, (url, resize) in enumerate(candidates):
        orders_feishu._safe_cdn(url)
        try:
            raw = orders_feishu._get_bytes(Request(url, headers={"Accept": "image/*", "User-Agent": "WB-Desk/1"}), 8 * 1024 * 1024)
        except HTTPError as exc:
            if exc.code in (404, 410) and i + 1 < len(candidates):
                exc.close()
                continue
            raise
        mime = _mime(raw)
        if resize:
            raw, mime = _small_jpeg(raw), "image/jpeg"
        return raw, mime


def load(photo, original, size):
    candidates = _sources(photo, original, size)
    key = size + ":" + candidates[0][0]
    with _lock:
        pending = _pending.get(key)
        if pending is None:
            _pending[key] = future = Future()
    if pending is not None:
        return pending.result()
    try:
        with closing(_db()) as db:
            row = db.execute("SELECT body,mime,etag FROM images WHERE key=? AND fetched>?",
                             (key, int(time.time()) - RETENTION)).fetchone()
        if row is None:
            raw, mime = _download(candidates)
            etag = '"' + hashlib.sha256(raw).hexdigest() + '"'
            with closing(_db()) as db, db:
                db.execute("INSERT OR REPLACE INTO images VALUES(?,?,?,?,?)", (key, int(time.time()), mime, etag, raw))
            row = (raw, mime, etag)
        future.set_result(row)
        return row
    except BaseException as exc:
        future.set_exception(exc)
        raise
    finally:
        with _lock:
            _pending.pop(key)
