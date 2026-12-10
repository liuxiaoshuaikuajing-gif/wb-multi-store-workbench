"""Exercise workbench listing sessions with a temporary database and a controlled clock."""

from contextlib import closing
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import shared
import workflow


class ListingSessionTests(unittest.TestCase):
    def setUp(self):
        self.start = 2_000_000_000
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        storage = patch.object(shared, "DATA", Path(directory.name))
        storage.start()
        self.addCleanup(storage.stop)
        clock = patch.object(workflow.time, "time", return_value=self.start)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        shared.init()
        workflow.init()
        with closing(shared.db()) as c, c:
            for shop in ("a", "b"):
                c.execute(
                    """INSERT INTO stores(id,name,credential,sandbox,readonly,scopes,expires,created)
                       VALUES(?,?,X'',0,0,10,?,?)""",
                    (shop, shop, self.start + 86400, self.start),
                )
        self.sessions = {s["id"]: workflow.launch(s)["launchToken"] for s in shared.stores()}

    def at_minute(self, minute):
        self.clock.return_value = self.start + 60 * minute

    def request(self, shop, action, **body):
        return workflow.bridge(
            action, self.sessions[shop], {"shopId": shop, "clientId": shop, "vendorCode": "SKU", **body}
        )

    def test_parallel_batches_continue_beyond_the_original_deadline(self):
        self.at_minute(29)
        for shop in self.sessions:
            self.request(shop, "bind")
        self.at_minute(56)
        attempts = {shop: self.request(shop, "reserve")["attemptId"] for shop in self.sessions}
        self.at_minute(83)
        for shop in self.sessions:
            self.request(shop, "result", attemptId=attempts[shop], status="accepted")
        self.at_minute(110)
        for shop in self.sessions:
            self.assertEqual(self.request(shop, "reserve")["action"], "skip")
        self.at_minute(138)
        self.assertEqual(self.request("a", "session")["shopId"], "a")
        self.at_minute(140)
        with self.assertRaises(PermissionError):
            self.request("b", "session")
        self.assertEqual(self.request("a", "reserve", vendorCode="SKU-2")["action"], "submit")

    def test_wrong_shop_and_rejected_operations_cannot_keep_idle_session_alive(self):
        self.request("b", "bind")
        self.at_minute(29)
        with self.assertRaises(PermissionError):
            self.request("b", "session", shopId="a")
        with self.assertRaises(ValueError):
            self.request("b", "reserve", clientId="a")
        self.at_minute(30)
        with self.assertRaises(PermissionError):
            self.request("b", "session")
        self.at_minute(31)
        with self.assertRaises(PermissionError):
            self.request("b", "reserve")

    def test_replacing_credentials_revokes_only_that_store_and_blocks_renewal(self):
        self.at_minute(29)
        for shop in self.sessions:
            self.request(shop, "session")
        with closing(shared.db()) as c, c:
            c.execute("UPDATE stores SET connection_version=connection_version+1 WHERE id='a'")
        self.at_minute(31)
        with self.assertRaises(PermissionError):
            self.request("a", "session")
        self.assertEqual(self.request("b", "session")["shopId"], "b")


if __name__ == "__main__":
    unittest.main()
