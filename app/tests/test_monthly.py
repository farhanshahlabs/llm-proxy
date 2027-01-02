"""Offline monthly client reports against synthetic request records."""
import calendar
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import clients
import store


class MonthlyReport(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=".")
        self.addCleanup(tmp.cleanup)
        self.store = store.Store(str(Path(tmp.name) / "records.db"))
        self.store.init()
        self.start = calendar.timegm((2024, 2, 1, 0, 0, 0))
        self.end = calendar.timegm((2024, 3, 1, 0, 0, 0))

    def add(self, **fields):
        row = dict(ts=self.start, tag="example", ip="test-address", status="ok",
                   error="omitted text", requested="omitted model")
        row.update(fields)
        self.store.log_request(row)

    def test_calendar_boundaries_cost_and_privacy(self):
        self.add(ts=self.start - 1, cost_usd=7)
        self.add(ts=self.end, cost_usd=7)
        self.add(internal=True, cost_usd=7)
        self.add(tag="another", cost_usd=7)
        self.add(prompt_tokens=21, completion_tokens=8, verdict="anonymised",
                 findings='{"email":2,"image_description":1,"omitted text":3}', cost_usd=0.1)
        self.add(ts=self.end - 1, verdict="kept_local")
        self.add(status="client_gone", prompt_tokens=999, cost_usd=0.2)
        self.assertEqual(clients.monthly(self.store, "example", "2024-02"),
                         dict(month="2024-02", requests=3, tokens_in=21, tokens_out=8,
                              cost_usd=0.3, kept_local=1, hidden={"email": 2, "image_description": 1, "other": 3}))

    def test_address_group_and_old_records(self):
        self.add(verdict="keep_local")
        self.add(tag="another", verdict="anonymise", findings='{"person":2}')
        self.add(tag=None, verdict="anonymise", findings='{"person":1,"secret":"omitted text"}')
        self.add(verdict="anonymise", findings="invalid")
        self.add(verdict="anonymise", findings="[]")
        self.add(ip="elsewhere")
        result = clients.monthly(self.store, "test-address", "2024-02", "ip")
        self.assertEqual(result["requests"], 5)
        self.assertEqual(result["hidden"], {"person": 3})
        self.assertEqual(result["kept_local"], 1)
        self.assertNotIn("omitted", json.dumps(result))

    def test_new_year_and_empty_month(self):
        self.add(ts=calendar.timegm((2025, 1, 1, 0, 0, 0)))
        self.assertEqual(clients.monthly(self.store, "example", "2024-12")["requests"], 0)
        self.assertEqual(clients.monthly(self.store, "example", "2025-01")["requests"], 1)

    def test_bad_month(self):
        for month in ("", "2024-2", "2024-13", "2024-00", "2024-01-02", "2024-W03"):
            with self.subTest(month=month), self.assertRaises(ValueError):
                clients.monthly(self.store, "example", month)
