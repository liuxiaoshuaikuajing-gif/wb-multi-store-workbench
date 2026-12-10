import tempfile
import threading
import time
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import customer_schedule as customer
import shared
import wb_ops


class CustomerScheduleTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = patch.object(shared, "DATA", Path(tmp.name))
        root.start()
        self.addCleanup(root.stop)
        shared.init()
        wb_ops.init_ops()
        self.shop = {
            "id": "local-a",
            "sandbox": False,
            "readonly": False,
            "scopes": 128,
            "expires": int(time.time()) + 3600,
        }
        self.other = dict(self.shop, id="local-b")
        with closing(shared.db()) as c, c:
            for s in (self.shop, self.other):
                c.execute(
                    "INSERT INTO stores(id,name,credential,sandbox,readonly,scopes,expires,created) VALUES(?,?,X'00',0,0,128,?,0)",
                    (s["id"], s["id"], s["expires"]),
                )
        customer.init()
        self.rows, self.posts, self.pages, self.answers = [], [], [], {}
        self.after_post = self.after_list = None
        wire = patch.object(wb_ops, "wb", side_effect=self.request)
        wire.start()
        self.addCleanup(wire.stop)

    def request(self, store, area, path, method="GET", body=None):
        self.assertEqual(area, "feedback")
        query = parse_qs(urlsplit(path).query)
        if method != "GET":
            self.posts.append((store["id"], method, body))
            if self.after_post:
                self.after_post()
            return {}
        if path.split("?")[0].endswith(("questions", "feedbacks")):
            kind = "questions" if "questions?" in path else "feedbacks"
            skip, size = int(query["skip"][0]), int(query["take"][0])
            self.pages.append(skip)
            if self.after_list:
                self.after_list()
            return {"data": {kind: self.rows[skip : skip + size]}}
        mid = query["id"][0]
        return {"data": {"id": mid, "answer": {"text": self.answers.get(mid, "")}}}

    def enable(self, kind="question", history=True, rules=None):
        s = customer.config(self.shop)["types"][kind]
        return customer.save(
            self.shop,
            {
                "kind": kind,
                "revision": s["revision"],
                "enabled": True,
                "minutes": 30,
                "includeExisting": history,
                "rules": s["rules"] if rules is None else rules,
            },
        )["types"][kind]["revision"]

    @staticmethod
    def item(mid, text, star=None, age=0):
        return {
            "id": mid,
            "text": text,
            "createdDate": datetime.fromtimestamp(time.time() - age, timezone.utc).isoformat(),
            "productValuation": star,
        }

    def test_seed_is_store_scoped_opt_in_and_does_not_restore_deleted_templates(self):
        self.assertEqual(6, len(wb_ops.templates(self.shop)))
        policy = customer.config(self.shop)
        self.assertTrue(all(not s["enabled"] for s in policy["types"].values()))
        self.assertTrue(all(not s["include_existing"] for s in policy["types"].values()))
        rule = policy["types"]["question"]["rules"][0]
        wb_ops.delete_template(self.shop, rule["templateId"])
        customer.init()
        self.assertEqual(5, len(wb_ops.templates(self.shop)))
        self.assertEqual(6, len(wb_ops.templates(self.other)))
        self.assertIsNone(customer.config(self.shop)["types"]["question"]["rules"][0]["text"])
        foreign = customer.config(self.other)["types"]["question"]["rules"][0]
        with self.assertRaises(ValueError):
            self.enable(rules=[foreign])
        with self.assertRaises(ValueError):
            customer.save(
                dict(self.shop, readonly=True),
                {"kind": "question", "revision": 1, "minutes": 30, "enabled": True, "rules": [foreign]},
            )

    def test_pagination_before_mutations_precedence_and_pending_deduplication(self):
        rules = customer.config(self.shop)["types"]["question"]["rules"]
        rules[1]["keywords"] = ["достав"]
        revision = self.enable(rules=rules)
        self.rows = [self.item("old-" + str(i), "прочее") for i in range(100)] + [
            self.item("last", "ДОСТАВКА")
        ]
        customer.scan(self.shop, "question", revision)
        customer.scan(self.shop, "question", revision)
        self.assertEqual([0, 100, 0, 100], self.pages)
        self.assertEqual(1, len(self.posts))
        self.assertEqual(rules[0]["text"], self.posts[0][2]["answer"]["text"])
        self.assertEqual(
            "pending", customer.config(self.shop)["types"]["question"]["unresolved"][0]["state"]
        )
        self.answers["last"] = rules[0]["text"]
        customer.verify(self.shop, "question", "last")
        self.assertEqual([], customer.config(self.shop)["types"]["question"]["unresolved"])

    def test_review_stars_keywords_already_answered_and_default_new_only(self):
        rule = customer.config(self.shop)["types"]["feedback"]["rules"][0]
        rule["keywords"] = ["удоб"]
        revision = self.enable("feedback", False, [rule])
        self.rows = [
            self.item("historical", "Удобно", 5, 100),
            self.item("good", "", 5),
            self.item("wrong stars", "удобно", 2),
            self.item("no keyword", "так себе", 5),
            self.item("answered", "удобно", 5),
        ]
        self.rows[1]["pros"] = "Очень удобно!"
        self.rows[-1]["answer"] = {"text": "Уже ответили"}
        customer.scan(self.shop, "feedback", revision)
        self.assertEqual(["good"], [p[2]["id"] for p in self.posts])
        self.assertEqual("POST", self.posts[0][1])

    def test_pause_during_scan_and_template_change_before_submit(self):
        rev = self.enable()
        self.rows = [self.item("row", "доставка")]
        self.after_list = lambda: customer.save(
            self.shop, {"kind": "question", "revision": rev, "pauseOnly": True}
        )
        customer.scan(self.shop, "question", rev)
        self.assertFalse(self.posts)
        self.after_list = None
        rev = self.enable()
        t = customer.config(self.shop)["types"]["question"]["rules"][0]

        def change(*args):
            wb_ops.save_template(self.shop, "question", t["name"], "Изменённый текст", t["templateId"])
            return ""

        with patch.object(wb_ops, "message_answer", side_effect=change):
            customer.scan(self.shop, "question", rev)
        self.assertFalse(self.posts)

    def test_uncertain_receipt_survives_restart_and_manual_scan_race(self):
        rev = self.enable()
        self.rows = [self.item("one", "доставка")]

        def timeout():
            raise shared.WBError("network unavailable", 0)

        self.after_post = timeout
        with self.assertRaises(shared.WBError):
            customer.scan(self.shop, "question", rev)
        customer.init()
        with self.assertRaises(customer.Held):
            customer.manual_reply(self.shop, "question", "one", "Ответ вручную")
        customer.scan(self.shop, "question", rev)
        self.assertEqual(1, len(self.posts))
        self.assertEqual(
            "review", customer.config(self.shop)["types"]["question"]["unresolved"][0]["state"]
        )
        self.assertIn("尚未", customer.verify(self.shop, "question", "one")["detail"])
        self.after_post = None
        barrier = threading.Barrier(2)

        def send():
            barrier.wait()
            try:
                customer.manual_reply(self.shop, "question", "two", "Ответ вручную")
            except customer.Held:
                pass

        workers = [threading.Thread(target=send) for _ in range(2)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        self.assertEqual(["one", "two"], [p[2]["id"] for p in self.posts])

    def test_definite_rate_limit_can_retry_and_preview_does_not_send(self):
        rev = self.enable()
        self.rows = [self.item("f", "достав")]
        self.assertEqual(1, len(customer.preview(self.shop, "question")["matches"]))
        self.assertEqual([], self.posts)

        def limit():
            raise shared.WBError("limit", 429, 10)

        self.after_post = limit
        with self.assertRaises(shared.WBError):
            customer.scan(self.shop, "question", rev)
        self.assertEqual([], customer.config(self.shop)["types"]["question"]["receipts"])
        self.after_post = None
        customer.scan(self.shop, "question", rev)
        self.assertEqual(2, len(self.posts))

    def test_message_id_is_scoped_by_shop_and_kind_and_permissions_are_rechecked(self):
        for shop, kind in ((self.shop, "question"), (self.shop, "feedback"), (self.other, "question")):
            customer.manual_reply(shop, kind, "shared-id", "Спасибо за вопрос!")
        self.assertEqual(3, len(self.posts))
        with self.assertRaises(ValueError):
            customer.manual_reply(dict(self.shop, scopes=0), "question", "denied", "Спасибо!")
        with self.assertRaises(ValueError):
            customer.manual_reply(dict(self.shop, expires=0), "question", "denied", "Спасибо!")
        with self.assertRaises(ValueError):
            customer.manual_reply(dict(self.shop, readonly=True), "question", "denied", "Спасибо!")
        rev = self.enable()
        self.rows = [self.item("blocked", "доставка")]
        with closing(shared.db()) as c, c:
            c.execute("UPDATE stores SET readonly=1 WHERE id=?", (self.shop["id"],))
        customer.scan(self.shop, "question", rev)
        self.assertEqual(3, len(self.posts))

    def test_tick_obeys_independent_intervals_and_skips_disabled_types(self):
        rev = self.enable()
        captured = []

        def schedule(fn, *args):
            captured.append(args)

        with patch.object(customer._workers, "submit", side_effect=schedule):
            try:
                customer.tick()
                customer.tick()
                self.assertEqual([(self.shop["id"], "question", rev)], captured)
            finally:
                customer._active.discard((self.shop["id"], "question"))
