"""Tests for the show-tracking methods of SupabaseDB, using a fake supabase
module that records queries instead of contacting a database."""

import importlib
import os
import sys
import types
import unittest
from unittest.mock import patch


class FakeQuery:
    def __init__(self, client, table):
        self.client, self.table, self.steps = client, table, []
        self.negate = False

    def __getattr__(self, name):
        def step(*args, **kwargs):
            self.steps.append((("not." if self.negate else "") + name, args))
            self.negate = False
            return self
        return step

    @property
    def not_(self):
        self.negate = True
        return self

    def execute(self):
        op = (self.table, [name for name, _ in self.steps])
        self.client.executed.append(op)
        if any(name in self.client.fail_on for name, _ in self.steps):
            raise RuntimeError("database error")
        return types.SimpleNamespace(data=self.client.data.get(self.table, []))


class FakeClient:
    def __init__(self):
        self.executed, self.fail_on, self.data = [], set(), {}

    def table(self, name):
        return FakeQuery(self, name)


def load_client_module():
    fake_supabase = types.ModuleType("supabase")
    fake_supabase.Client = object
    fake_supabase.create_client = lambda *_: FakeClient()
    with patch.dict(sys.modules, {"supabase": fake_supabase}), patch.dict(
        os.environ, {"SUPABASE_URL": "https://example.invalid", "SUPABASE_SERVICE_KEY": "key"}
    ):
        sys.modules.pop("supabase_client", None)
        module = importlib.import_module("supabase_client")
        db = module.SupabaseDB()
    sys.modules.pop("supabase_client", None)
    return db


class ShowTrackingMethodsTests(unittest.TestCase):
    def setUp(self):
        self.db = load_client_module()
        self.client = self.db.client

    def test_listed_shows_reads_history_filtered_by_status(self):
        self.client.data["houseseats_all_shows"] = [{"id": "1", "status": "listed"}]
        self.assertEqual(set(self.db.get_listed_shows("houseseats")), {"1"})
        self.assertEqual(self.client.executed, [("houseseats_all_shows", ["select", "eq"])])

    def test_save_is_one_upsert_and_skips_empty(self):
        self.db.save_shows("fillaseat", [])
        self.assertEqual(self.client.executed, [])
        self.db.save_shows("fillaseat", [{"id": "1"}])
        self.assertEqual(self.client.executed, [("fillaseat_all_shows", ["upsert"])])

    def test_get_shows_with_no_ids_skips_the_query(self):
        self.assertEqual(self.db.get_shows("houseseats", []), {})
        self.assertEqual(self.client.executed, [])

    def test_mark_alerted_updates_only_given_ids(self):
        self.db.mark_alerted("houseseats", ["1", "2"], "2026-12-04T00:00:00+00:00")
        self.assertEqual(self.client.executed, [("houseseats_all_shows", ["update", "in_"])])

    def test_tracking_reads_raise_instead_of_returning_empty(self):
        self.client.fail_on = {"select"}
        for call in (lambda: self.db.get_listed_shows("houseseats"),
                     lambda: self.db.get_shows("fillaseat", ["1"]),
                     lambda: self.db.get_pending_alerts("houseseats")):
            with self.assertRaises(RuntimeError):
                call()

    def test_current_shows_command_reads_listed_history(self):
        self.client.data["fillaseat_all_shows"] = [{"id": "1", "name": "A"}]
        self.assertEqual(self.db.get_fillaseat_current_shows(), [{"id": "1", "name": "A"}])
        self.assertEqual(self.client.executed, [("fillaseat_all_shows", ["select", "eq", "order"])])


class PerformanceMethodsTests(unittest.TestCase):
    def setUp(self):
        self.db = load_client_module()
        self.client = self.db.client

    def test_due_shows_are_listed_and_ordered_oldest_check_first(self):
        self.db.get_shows_due_for_date_check("houseseats", 2)
        self.assertEqual(self.client.executed, [("houseseats_all_shows", ["select", "eq", "order", "limit"])])

    def test_insert_skips_empty_and_never_overwrites(self):
        self.db.insert_performances("fillaseat", [])
        self.assertEqual(self.client.executed, [])
        self.db.insert_performances("fillaseat", [{"id": "1"}])
        self.assertEqual(self.client.executed, [("fillaseat_performances", ["upsert"])])

    def test_reads_raise_instead_of_returning_empty(self):
        self.client.fail_on = {"select"}
        for call in (lambda: self.db.get_performance_states("houseseats", "1"),
                     lambda: self.db.get_pending_performances("fillaseat")):
            with self.assertRaises(RuntimeError):
                call()


if __name__ == "__main__":
    unittest.main()
