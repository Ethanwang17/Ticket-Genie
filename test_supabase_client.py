"""Tests for the scrape-cycle methods of SupabaseDB, using a fake supabase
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


SHOWS = {"1": {"name": "A", "url": "u", "image_url": "i"}, "2": {"name": "B", "url": "u", "image_url": "i"}}


class ScrapeCycleMethodsTests(unittest.TestCase):
    def setUp(self):
        self.db = load_client_module()
        self.client = self.db.client

    def test_replace_upserts_before_deleting_unlisted_rows(self):
        self.db.replace_houseseats_current_shows(SHOWS)
        self.assertEqual(self.client.executed, [
            ("houseseats_current_shows", ["upsert"]),
            ("houseseats_current_shows", ["delete", "not.in_"]),
        ])

    def test_failed_upsert_deletes_nothing_and_raises(self):
        self.client.fail_on = {"upsert"}
        with self.assertRaises(RuntimeError):
            self.db.replace_fillaseat_current_shows(SHOWS)
        self.assertEqual([ops for _, ops in self.client.executed], [["upsert"]])

    def test_replace_refuses_an_empty_list(self):
        with self.assertRaises(ValueError):
            self.db.replace_houseseats_current_shows({})
        self.assertEqual(self.client.executed, [])

    def test_read_failure_raises_instead_of_returning_empty(self):
        self.client.fail_on = {"select"}
        with self.assertRaises(RuntimeError):
            self.db.get_houseseats_existing_shows()
        with self.assertRaises(RuntimeError):
            self.db.get_fillaseat_known_ids(["1"])

    def test_known_ids_reads_history(self):
        self.client.data["houseseats_all_shows"] = [{"id": "1"}]
        self.assertEqual(self.db.get_houseseats_known_ids(["1", "2"]), {"1"})
        self.assertEqual(self.db.get_houseseats_known_ids([]), set())


if __name__ == "__main__":
    unittest.main()
