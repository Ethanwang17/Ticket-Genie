"""Regression checks for bounded scraper and notification HTTP calls.

These tests load the bot modules with stand-in database services and mock every
network boundary exercised here, so they cannot contact Discord, Supabase, the
scraped sites, or Pushover.
"""

import ast
import asyncio
import importlib.util
import os
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import requests


ROOT = Path(__file__).parent


class FakeDatabase:
    def __init__(self):
        self.current_shows = {"stored": {"name": "Stored show"}}
        self.operations = []

    def get_houseseats_existing_shows(self):
        return self.current_shows.copy()

    def add_to_houseseats_all_shows(self, shows):
        self.operations.append(("history", shows))

    def delete_all_houseseats_current_shows(self):
        self.operations.append(("delete", None))
        self.current_shows = {}

    def insert_houseseats_current_shows(self, shows):
        self.operations.append(("insert", shows))
        self.current_shows = shows.copy()


class FakeResponse:
    status_code = 200
    text = ""

    def raise_for_status(self):
        return None


def load_bot_module(filename):
    """Import one bot with no real database or fake-user-agent initialization."""
    module_name = f"timeout_test_{filename.replace('.py', '')}"
    fake_supabase = types.ModuleType("supabase_client")
    fake_supabase.SupabaseDB = FakeDatabase
    fake_useragent = types.ModuleType("fake_useragent")
    fake_useragent.UserAgent = lambda: types.SimpleNamespace(random="test-agent")
    old_supabase = sys.modules.get("supabase_client")
    old_useragent = sys.modules.get("fake_useragent")
    sys.modules["supabase_client"] = fake_supabase
    sys.modules["fake_useragent"] = fake_useragent
    try:
        spec = importlib.util.spec_from_file_location(module_name, ROOT / filename)
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
        return module
    finally:
        sys.modules.pop(module_name, None)
        if old_supabase is None:
            sys.modules.pop("supabase_client", None)
        else:
            sys.modules["supabase_client"] = old_supabase
        if old_useragent is None:
            sys.modules.pop("fake_useragent", None)
        else:
            sys.modules["fake_useragent"] = old_useragent


def discard_scheduled_coroutine(coroutine, _loop):
    coroutine.close()


class TimeoutRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.environment = patch.dict(
            os.environ,
            {
                "HOUSESEATS_DISCORD_CHANNEL_ID": "1",
                "FILLASEAT_DISCORD_CHANNEL_ID": "1",
            },
            clear=False,
        )
        cls.environment.start()
        cls.house = load_bot_module("house_seats_bot.py")
        cls.fill = load_bot_module("fill_a_seat_bot.py")

    @classmethod
    def tearDownClass(cls):
        cls.environment.stop()

    def test_every_scraper_http_call_has_a_timeout(self):
        for filename in ("house_seats_bot.py", "fill_a_seat_bot.py"):
            tree = ast.parse((ROOT / filename).read_text())
            request_calls = [
                call
                for call in ast.walk(tree)
                if isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and call.func.attr in {"get", "post", "head"}
                and isinstance(call.func.value, ast.Name)
                and call.func.value.id in {"requests", "session"}
            ]
            self.assertTrue(request_calls)
            for call in request_calls:
                self.assertTrue(
                    any(keyword.arg == "timeout" for keyword in call.keywords),
                    f"missing timeout in {filename}:{call.lineno}",
                )

    def test_login_timeout_finishes_cycle_and_a_later_cycle_recovers(self):
        class TimedOutLoginSession:
            closed = False

            def post(self, *_args, **kwargs):
                self.login_timeout = kwargs["timeout"]
                raise requests.Timeout("login timed out")

            def close(self):
                self.closed = True

        class WorkingSession:
            closed = False

            def post(self, *_args, **kwargs):
                self.login_timeout = kwargs["timeout"]
                return FakeResponse()

            def get(self, *_args, **kwargs):
                self.shows_timeout = kwargs["timeout"]
                return FakeResponse()

            def close(self):
                self.closed = True

        timed_out, working = TimedOutLoginSession(), WorkingSession()
        self.house.db = FakeDatabase()
        self.house.bot = types.SimpleNamespace(loop=object())
        with patch.object(self.house.requests, "Session", side_effect=[timed_out, working]), patch.object(
            self.house.asyncio, "run_coroutine_threadsafe", side_effect=discard_scheduled_coroutine
        ):
            self.house.scrape_and_process()
            self.house.scrape_and_process()

        self.assertTrue(timed_out.closed)
        self.assertTrue(working.closed)
        self.assertEqual(working.login_timeout, self.house.HTTP_TIMEOUT)
        self.assertEqual(working.shows_timeout, self.house.HTTP_TIMEOUT)

    def test_show_request_failure_preserves_stored_shows(self):
        class FailedShowsResponse:
            status_code = 502
            status_checked = False

            def raise_for_status(self):
                self.status_checked = True
                raise requests.HTTPError("bad gateway")

        class FailedShowsSession:
            closed = False

            def post(self, *_args, **kwargs):
                self.login_timeout = kwargs["timeout"]
                return FakeResponse()

            def get(self, *_args, **kwargs):
                self.shows_timeout = kwargs["timeout"]
                return self.shows_response

            def close(self):
                self.closed = True

        database = FakeDatabase()
        session = FailedShowsSession()
        session.shows_response = FailedShowsResponse()
        self.house.db = database
        self.house.bot = types.SimpleNamespace(loop=object())
        with patch.object(self.house.requests, "Session", return_value=session), patch.object(
            self.house.asyncio, "run_coroutine_threadsafe", side_effect=discard_scheduled_coroutine
        ):
            self.house.scrape_and_process()

        self.assertEqual(database.current_shows, {"stored": {"name": "Stored show"}})
        self.assertEqual(database.operations, [])
        self.assertTrue(session.closed)
        self.assertTrue(session.shows_response.status_checked)
        self.assertEqual(session.login_timeout, self.house.HTTP_TIMEOUT)
        self.assertEqual(session.shows_timeout, self.house.HTTP_TIMEOUT)

    def test_pushover_timeout_is_caught_for_both_bots(self):
        for module, token_name in (
            (self.house, "HOUSESEATS_PUSHOVER_API_TOKEN"),
            (self.fill, "FILLASEAT_PUSHOVER_API_TOKEN"),
        ):
            with patch.dict(
                os.environ,
                {"PUSHOVER_USER_KEY": "user", token_name: "token"},
                clear=False,
            ), patch.object(module.requests, "post", side_effect=requests.Timeout("Pushover timed out")) as post:
                module.send_pushover_notification("test message")

            self.assertEqual(post.call_args.kwargs["timeout"], module.HTTP_TIMEOUT)


if __name__ == "__main__":
    unittest.main()
