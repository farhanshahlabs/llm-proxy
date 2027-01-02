"""Offline checks for Activity and the privacy header. No provider or running proxy."""
import sqlite3
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cloudroute
import formats
from privacykit import restore
from privacykit import sanitize
from privacykit import vault


class ActivityTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=".")
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "activity.db"
        self.gateway = g = cloudroute.CloudGateway.__new__(cloudroute.CloudGateway)
        g.log = cloudroute.CloudLog(self.db)
        g.log_event = Mock()
        g.problems = Mock(return_value=[])
        g.settings = Mock(return_value={"gatekeeper": {"images": True}})
        g.vault = vault.Vault(None)
        g._gatekeeper = lambda second=False: None if second else Mock()          # no second look
        g._reading = Mock(return_value="a tree")
        g.checker = Mock()
        checks = g.checker.at.return_value
        checks.scan_request.return_value = {"verdict": "send", "findings": []}
        checks.replaced.side_effect = lambda *args: (*sanitize.anonymise_request(*args), [], [])

    def fallback(self, reason):
        self.gateway.check = Mock(side_effect=cloudroute.Kept(reason))
        caller = {"tag": "demo", "approved_key": True, "cloud_allowed": True}
        result = self.gateway.handle(Mock(), {"messages": [{"role": "user", "content": "private input"}]},
                                     "example", ["example"], caller, "demo", 1, {})
        self.assertEqual(result[0], "best")

    def test_local_reason_without_input_or_error_details(self):
        self.fallback("an image could not be checked (private error)")
        row, = self.gateway.log.list()
        self.assertEqual(row["reason"], "An image could not be checked safely.")
        self.assertEqual(row["verdict"], "kept_local")
        self.assertEqual(row, self.gateway.log.list(with_request=True, entry_id=row["id"])[0])
        self.assertNotIn("request", row)
        with sqlite3.connect(self.db) as db:
            payload = db.execute("SELECT request FROM cloud_log").fetchone()[0]
        db.close()
        self.assertNotIn(b"private", zlib.decompress(payload))

    def test_log_failure_does_not_prevent_local_answer(self):
        self.gateway.log.add = Mock(side_effect=sqlite3.OperationalError())
        self.fallback("the privacy check timed out")

    def pictures(self, decisions, strip):
        part = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}
        body = {"messages": [{"role": "user", "content": [part] * len(decisions)}]}
        with patch.object(cloudroute.images_mod, "image_verdict", side_effect=decisions), \
                patch.object(cloudroute.images_mod, "strip_image_metadata", side_effect=strip):
            return self.gateway.check(body, "demo")

    def test_description_alone_changes_log_and_reply_header(self):
        body, report, session = self.pictures([("send_description", "a tree")], [])
        self.gateway.log.add(verdict=report["verdict"], counts=report["counts"], request=body)
        row, = self.gateway.log.list()
        self.assertEqual(row["verdict"], "anonymised")
        self.assertEqual(row["counts"], {"image_description": 1})
        self.assertEqual(self.gateway.log.list(with_request=True)[0]["request"], body)
        self.assertEqual(body["messages"][0]["content"][0]["type"], "text")
        handler, response = Mock(), Mock(usage={})
        response.json.return_value = {"choices": []}
        self.gateway._relay(handler, response, False, session, restore._Table({}), "model", "provider", report, {}, {},
                            formats.reply_for(formats.CHAT, body, "model"))
        handler.send_header.assert_any_call("X-LocalLLM-Privacy", "anonymised (image_description 1)")

    def test_metadata_fallback_counts_only_descriptions(self):
        body, report, _ = self.pictures([("send_original", "a tree")] * 2 + [("send_description", "a tree")],
                                        ["data:image/png;base64,AA==", ValueError()])
        self.assertEqual([p["type"] for p in body["messages"][0]["content"]], ["image_url", "text", "text"])
        self.assertEqual(report["counts"], {"image_description": 2})
        self.assertEqual(report["replaced"], 2)

    def test_clean_original_is_unchanged(self):
        _, report, _ = self.pictures([("send_original", "a tree")], ["data:image/png;base64,AA=="])
        self.assertEqual(report["verdict"], "sent")
        self.assertEqual(report["counts"], {})
