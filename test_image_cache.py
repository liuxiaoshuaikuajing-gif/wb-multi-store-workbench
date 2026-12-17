import io
import sqlite3
import struct
import tempfile
import threading
import unittest
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import image_cache
import orders_feishu
import shared


BASE = "https://basket-01.wbbasket.ru/vol1/part1/111/images/"
SMALL = BASE + "tm/1.webp"
LARGE = BASE + "big/1.webp"
WEBP = b"RIFF0000WEBP"


class WorkbenchImagesTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        data = patch.object(shared, "DATA", Path(temp.name))
        data.start()
        self.addCleanup(data.stop)
        image_cache.init()

    def test_sizes_legacy_links_persistence_and_expiration(self):
        at = 1800000000
        calls = []
        def fetch(req, limit):
            calls.append(req.full_url)
            return WEBP + str(len(calls)).encode()
        legacy = BASE + "c516x688/1.webp"
        with patch.object(orders_feishu, "_get_bytes", side_effect=fetch), patch("time.time", return_value=at) as clock:
            small = image_cache.load({}, legacy, "thumb")
            self.assertEqual(calls, [SMALL])
            large = image_cache.load({"tm": SMALL, "big": LARGE}, "", "full")
            self.assertNotEqual(small[2], large[2])
            self.assertEqual(calls, [SMALL, LARGE])
            image_cache.init()
            clock.return_value = at + image_cache.RETENTION - 1
            self.assertEqual(small, image_cache.load({"tm": SMALL}, "", "thumb"))
            image_cache.cleanup()
            self.assertEqual(len(calls), 2)
            clock.return_value += 1
            self.assertNotEqual(image_cache.load({}, legacy, "thumb")[2], small[2])
            image_cache.cleanup()
            with closing(sqlite3.connect(str(shared.DATA / "wb-images.sqlite3"))) as db:
                self.assertEqual(db.execute("select key from images").fetchall(), [("thumb:" + SMALL,)])

    def test_missing_small_variant_uses_next_thumbnail_and_failures_can_retry(self):
        legacy = BASE + "c516x688/1.webp"
        replies = [HTTPError(SMALL, 503, "Unavailable", {}, io.BytesIO()),
                   HTTPError(SMALL, 404, "Missing", {}, io.BytesIO()), WEBP]
        with patch.object(orders_feishu, "_get_bytes", side_effect=replies) as fetch:
            with self.assertRaises(HTTPError):
                image_cache.load({}, legacy, "thumb")
            self.assertEqual(image_cache.load({}, legacy, "thumb")[0], WEBP)
            self.assertEqual([c.args[0].full_url for c in fetch.call_args_list],
                             [SMALL, SMALL, BASE + "c246x328/1.webp"])

    def test_simultaneous_first_reads_share_one_download(self):
        entered, release = threading.Event(), threading.Event()
        def fetch(req, limit):
            entered.set()
            self.assertTrue(release.wait(3))
            return WEBP
        with patch.object(orders_feishu, "_get_bytes", side_effect=fetch) as origin, ThreadPoolExecutor(6) as workers:
            pending = [workers.submit(image_cache.load, {"tm": SMALL}, "", "thumb") for _ in range(6)]
            self.assertTrue(entered.wait(3))
            release.set()
            self.assertTrue(all(f.result(timeout=3)[0] == WEBP for f in pending))
            self.assertEqual(origin.call_count, 1)

    def test_opaque_legacy_image_is_reduced_before_sending_to_the_list(self):
        def chunk(tag, data):
            return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))
        header = struct.pack(">IIBBBBB", 640, 400, 8, 2, 0, 0, 0)
        image = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
                 + chunk(b"IDAT", zlib.compress((b"\0" + b"abc" * 640) * 400)) + chunk(b"IEND", b""))
        url = "https://basket-01.wbbasket.ru/legacy-cover.png"
        with patch.object(orders_feishu, "_get_bytes", return_value=image):
            raw, mime, _ = image_cache.load({}, url, "thumb")
            self.assertEqual(mime, "image/jpeg")
            frame = raw.index(b"\xff\xc0")
            self.assertEqual(struct.unpack_from(">HH", raw, frame + 5), (100, 160))
            self.assertEqual(image_cache.load({}, url, "full")[0], image)
