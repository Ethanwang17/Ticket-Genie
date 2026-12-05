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
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import requests


ROOT = Path(__file__).parent


class FakeDatabase:
    """Stand-in for SupabaseDB's scrape-cycle methods, for either site.

    Like the real client, a failing method raises. Add a method's name (without
    the site, e.g. "existing_shows") to fail_on to make it raise."""

    def __init__(self, current=None, history=()):
        self.current_shows = {"stored": {"name": "Stored show"}} if current is None else dict(current)
        self.history = set(self.current_shows) | set(history)
        self.operations = []
        self.fail_on = set()

    def _maybe_fail(self, name):
        if name in self.fail_on:
            raise RuntimeError(f"database unavailable ({name})")

    def existing_shows(self):
        self._maybe_fail("existing_shows")
        return self.current_shows.copy()

    def known_ids(self, show_ids):
        self._maybe_fail("known_ids")
        return self.history & set(show_ids)

    def add_to_all_shows(self, shows):
        self._maybe_fail("add_to_all_shows")
        self.operations.append(("history", set(shows)))
        self.history |= set(shows)

    def replace_current_shows(self, shows):
        self._maybe_fail("replace_current_shows")
        self.operations.append(("replace", set(shows)))
        self.current_shows = dict(shows)

    def __getattr__(self, name):
        # Map get_houseseats_existing_shows -> existing_shows, and so on
        for site in ("houseseats", "fillaseat"):
            for real, generic in (
                (f"get_{site}_existing_shows", "existing_shows"),
                (f"get_{site}_known_ids", "known_ids"),
                (f"add_to_{site}_all_shows", "add_to_all_shows"),
                (f"replace_{site}_current_shows", "replace_current_shows"),
            ):
                if name == real:
                    return getattr(self, generic)
        raise AttributeError(name)


class FakeResponse:
    def __init__(self, text="", status_code=200):
        self.text = text
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"status {self.status_code}")


LOGIN_FORM = FakeResponse('<form><input type="password" name="password"></form>')
EMPTY_PAGE = FakeResponse("<div>No shows</div>")
SHOWS_PAGE = FakeResponse(
    '<h1><a href="./tickets/view/?showid=101">Show One</a></h1>'
    '<h1><a href="./tickets/view/?showid=102">Show Two</a></h1>'
)


class ScriptedSession:
    """A requests.Session stand-in that replays scripted replies in order.
    A reply that is an exception is raised instead of returned."""

    def __init__(self, gets=(), posts=()):
        self.gets = list(gets)
        self.posts = list(posts)
        self.posts_made = []
        self.timeouts = []
        self.urls = []
        self.cookies = requests.cookies.RequestsCookieJar()

    def _next(self, replies, kwargs):
        self.timeouts.append(kwargs["timeout"])
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def get(self, url, *_args, **kwargs):
        self.urls.append(url)
        return self._next(self.gets, kwargs)

    def post(self, *_args, **kwargs):
        self.posts_made.append(kwargs)
        return self._next(self.posts, kwargs)


def load_bot_module(filename):
    """Import one bot with a stand-in database."""
    module_name = f"timeout_test_{filename.replace('.py', '')}"
    fake_supabase = types.ModuleType("supabase_client")
    fake_supabase.SupabaseDB = FakeDatabase
    old_supabase = sys.modules.get("supabase_client")
    sys.modules["supabase_client"] = fake_supabase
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


def discard_scheduled_coroutine(coroutine, _loop):
    coroutine.close()


async def _noop():
    return None


class Recorder:
    """Replaces an async function: records each call's arguments and returns a
    coroutine that does nothing, so no Discord or Pushover call is made."""

    def __init__(self):
        self.calls = []

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return _noop()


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

    def setUp(self):
        # Each test starts with no saved session, a fresh guard and a cookie
        # file in a temporary folder, so nothing is written into the repo.
        self.tmp = tempfile.TemporaryDirectory()
        self.house.session = None
        self.house.show_count_guard = self.house.ShowCountGuard("HouseSeats")
        self.house.HOUSESEATS_COOKIES_PATH = os.path.join(self.tmp.name, "cookies.json")
        self.house.returning_show_filter = self.house.ReturningShowFilter("HouseSeats")
        self.house.login_backoff = self.house.LoginBackoff("HouseSeats")
        self.house.failure_alerts = self.house.FailureAlerts("HouseSeats")
        # Most tests use a one-page list; the paging tests set this themselves
        self.house.houseseats_paging = False
        self.house.houseseats_page_size = 100
        sleep = patch.object(self.house.time, "sleep")
        sleep.start()
        self.addCleanup(sleep.stop)
        self.house.bot = types.SimpleNamespace(loop=object())

    def tearDown(self):
        self.tmp.cleanup()

    def run_house_cycles(self, sessions, count):
        """Run scrape cycles. Returns (Session mock, notifications, channel messages)."""
        notify, channel = Recorder(), Recorder()
        with patch.object(self.house.requests, "Session", side_effect=sessions) as make_session, patch.object(
            self.house.asyncio, "run_coroutine_threadsafe", side_effect=discard_scheduled_coroutine
        ), patch.object(self.house, "notify_users_about_new_shows", notify), patch.object(
            self.house, "send_discord_message", channel
        ):
            for _ in range(count):
                self.house.scrape_and_process()
        alerted = [set(args[0]) for args, _ in notify.calls]
        messages = [kwargs.get("message_text") for _, kwargs in channel.calls]
        return make_session, alerted, messages

    def test_login_timeout_finishes_cycle_and_a_later_cycle_recovers(self):
        session = ScriptedSession(
            gets=[LOGIN_FORM, LOGIN_FORM, SHOWS_PAGE],
            posts=[requests.Timeout("login timed out"), FakeResponse()],
        )
        self.house.db = FakeDatabase()

        self.run_house_cycles([session], 2)

        self.assertEqual(len(session.posts_made), 2)
        self.assertEqual(self.house.db.current_shows.keys(), {"101", "102"})
        self.assertTrue(all(t == self.house.HTTP_TIMEOUT for t in session.timeouts))

    def test_show_request_failure_preserves_stored_shows(self):
        failed = FakeResponse(status_code=502)
        session = ScriptedSession(gets=[failed])
        database = FakeDatabase()
        self.house.db = database

        self.run_house_cycles([session], 1)

        self.assertEqual(database.current_shows, {"stored": {"name": "Stored show"}})
        self.assertEqual(database.operations, [])
        self.assertEqual(session.timeouts, [self.house.HTTP_TIMEOUT])

    def test_saved_session_is_reused_without_logging_in(self):
        session = ScriptedSession(gets=[SHOWS_PAGE, SHOWS_PAGE, SHOWS_PAGE])
        self.house.db = FakeDatabase()

        make_session, _, _ = self.run_house_cycles([session], 3)

        self.assertEqual(make_session.call_count, 1)
        self.assertEqual(session.posts_made, [])

    def test_expired_session_logs_in_once_and_saves_cookies(self):
        session = ScriptedSession(gets=[LOGIN_FORM, SHOWS_PAGE, SHOWS_PAGE], posts=[FakeResponse()])
        self.house.db = FakeDatabase()

        self.run_house_cycles([session], 2)

        self.assertEqual(len(session.posts_made), 1)
        self.assertTrue(os.path.exists(self.house.HOUSESEATS_COOKIES_PATH))

    def test_empty_scrape_after_login_keeps_stored_shows(self):
        session = ScriptedSession(gets=[LOGIN_FORM, EMPTY_PAGE], posts=[FakeResponse()])
        database = FakeDatabase()
        self.house.db = database

        _, alerted, messages = self.run_house_cycles([session], 1)

        self.assertEqual(database.current_shows, {"stored": {"name": "Stored show"}})
        self.assertEqual(database.operations, [])
        self.assertEqual(alerted, [])
        self.assertEqual(len(messages), 1)  # the guard's one warning

    def test_first_cycle_finds_shows_on_later_pages(self):
        page_one = FakeResponse("".join(
            f'<h1><a href="./tickets/view/?showid={n}">Show {n}</a></h1>' for n in range(1, 4)
        ))
        page_two = FakeResponse('<h1><a href="./tickets/view/?showid=4">Show 4</a></h1>')
        session = ScriptedSession(gets=[page_one, page_two])
        self.house.houseseats_paging = None
        self.house.db = FakeDatabase()

        self.run_house_cycles([session], 1)

        self.assertTrue(self.house.houseseats_paging)
        self.assertEqual(self.house.db.current_shows.keys(), {"1", "2", "3", "4"})
        self.assertIn("start=3", session.urls[1])

    def test_unpaged_list_is_probed_once_then_left_alone(self):
        # The endpoint ignores start= and sends the same list again
        session = ScriptedSession(gets=[SHOWS_PAGE, SHOWS_PAGE, SHOWS_PAGE])
        self.house.houseseats_paging = None
        self.house.db = FakeDatabase()

        self.run_house_cycles([session], 2)

        self.assertFalse(self.house.houseseats_paging)
        self.assertEqual(len(session.urls), 3)  # page 1 + probe, then page 1 only

    def test_show_that_returns_quickly_is_not_alerted_again(self):
        without_two = FakeResponse('<h1><a href="./tickets/view/?showid=101">Show One</a></h1>')
        session = ScriptedSession(gets=[SHOWS_PAGE, without_two, SHOWS_PAGE])
        self.house.db = FakeDatabase(current={})

        _, alerted, _ = self.run_house_cycles([session], 3)

        # Only the first cycle alerts; the quick return of 102 does not
        self.assertEqual(alerted, [{"101", "102"}])

    # --- Database failures (audit C2, C3) ---

    def test_database_read_failure_sends_no_alerts_and_writes_nothing(self):
        session = ScriptedSession(gets=[SHOWS_PAGE])
        self.house.db = FakeDatabase()
        self.house.db.fail_on = {"existing_shows"}

        _, alerted, _ = self.run_house_cycles([session], 1)

        self.assertEqual(alerted, [])
        self.assertEqual(self.house.db.operations, [])

    def test_history_lookup_failure_sends_no_alerts(self):
        session = ScriptedSession(gets=[SHOWS_PAGE])
        self.house.db = FakeDatabase()
        self.house.db.fail_on = {"known_ids"}

        _, alerted, _ = self.run_house_cycles([session], 1)

        self.assertEqual(alerted, [])
        self.assertEqual(self.house.db.operations, [])

    def test_failed_history_write_stops_before_current_table_changes(self):
        session = ScriptedSession(gets=[SHOWS_PAGE])
        self.house.db = FakeDatabase()
        self.house.db.fail_on = {"add_to_all_shows"}

        _, alerted, _ = self.run_house_cycles([session], 1)

        self.assertEqual(alerted, [])
        self.assertEqual(self.house.db.current_shows, {"stored": {"name": "Stored show"}})

    # --- New-show detection (audit H1) ---

    def test_cleared_current_table_does_not_reannounce_known_shows(self):
        session = ScriptedSession(gets=[SHOWS_PAGE])
        self.house.db = FakeDatabase(current={}, history={"101", "102"})

        _, alerted, _ = self.run_house_cycles([session], 1)

        self.assertEqual(alerted, [])
        self.assertEqual(self.house.db.current_shows.keys(), {"101", "102"})

    def test_brand_new_show_is_alerted_even_when_current_table_is_empty(self):
        session = ScriptedSession(gets=[SHOWS_PAGE])
        self.house.db = FakeDatabase(current={}, history={"101"})

        _, alerted, _ = self.run_house_cycles([session], 1)

        self.assertEqual(alerted, [{"102"}])

    def test_show_returning_after_cooldown_is_alerted(self):
        without_two = FakeResponse('<h1><a href="./tickets/view/?showid=101">Show One</a></h1>')
        session = ScriptedSession(gets=[without_two, SHOWS_PAGE])
        self.house.db = FakeDatabase(current={"101": {}, "102": {}})
        self.house.returning_show_filter = self.house.ReturningShowFilter("HouseSeats", cooldown_seconds=0)

        _, alerted, _ = self.run_house_cycles([session], 2)

        self.assertEqual(alerted, [{"102"}])

    # --- Logins (audit H3, H4) ---

    def test_rejected_login_backs_off_instead_of_retrying_every_cycle(self):
        session = ScriptedSession(gets=[LOGIN_FORM, LOGIN_FORM, LOGIN_FORM, LOGIN_FORM], posts=[FakeResponse()])
        self.house.db = FakeDatabase()

        self.run_house_cycles([session], 3)

        self.assertEqual(len(session.posts_made), 1)
        self.assertEqual(self.house.login_backoff.failures, 1)
        self.assertFalse(os.path.exists(self.house.HOUSESEATS_COOKIES_PATH))

    def test_empty_list_soon_after_login_does_not_log_in_again(self):
        session = ScriptedSession(gets=[LOGIN_FORM, SHOWS_PAGE, EMPTY_PAGE], posts=[FakeResponse()])
        self.house.db = FakeDatabase()

        self.run_house_cycles([session], 2)

        self.assertEqual(len(session.posts_made), 1)

    # --- Failure alerts (audit H5) ---

    def test_repeated_failures_alert_once_then_report_recovery(self):
        failed = FakeResponse(status_code=502)
        session = ScriptedSession(gets=[failed] * 5 + [SHOWS_PAGE])
        self.house.db = FakeDatabase(current={"101": {}, "102": {}})

        _, _, messages = self.run_house_cycles([session], 6)

        self.assertEqual(len(messages), 2)
        self.assertIn("is failing", messages[0])
        self.assertIn("recovered", messages[1])

    def test_single_failure_posts_nothing(self):
        session = ScriptedSession(gets=[FakeResponse(status_code=502), SHOWS_PAGE])
        self.house.db = FakeDatabase(current={"101": {}, "102": {}})

        _, _, messages = self.run_house_cycles([session], 2)

        self.assertEqual(messages, [])

    # --- Pagination (audit H6) ---

    def test_unpaged_list_is_checked_again_when_it_grows(self):
        three = FakeResponse("".join(
            f'<h1><a href="./tickets/view/?showid={n}">Show {n}</a></h1>' for n in range(1, 4)
        ))
        session = ScriptedSession(gets=[three, three])
        self.house.houseseats_paging = False
        self.house.houseseats_page_size = 2
        self.house.db = FakeDatabase(current={})

        self.run_house_cycles([session], 1)

        self.assertEqual(len(session.urls), 2)  # page 1 + a fresh check
        self.assertFalse(self.house.houseseats_paging)
        self.assertEqual(self.house.houseseats_page_size, 3)

    def test_both_bots_send_one_fixed_user_agent(self):
        source = (ROOT / "fill_a_seat_bot.py").read_text() + (ROOT / "house_seats_bot.py").read_text()
        self.assertNotIn("fake_useragent", source)
        self.assertNotIn("Accept-Encoding", source)
        self.assertEqual(self.fill.headers["User-Agent"], self.house.page_headers()["User-Agent"])

    # --- FillASeat ---

    def fill_setup(self, events=None, login_ok=True, current=None, history=()):
        fill = self.fill
        fill.db = FakeDatabase(current=current, history=history)
        fill.show_count_guard = fill.ShowCountGuard("FillASeat")
        fill.returning_show_filter = fill.ReturningShowFilter("FillASeat")
        fill.login_backoff = fill.LoginBackoff("FillASeat")
        fill.COOKIES_PATH = os.path.join(self.tmp.name, "fill_cookies.json")
        self.fill_logins = []
        patches = [
            patch.object(fill, "fetch_events", side_effect=lambda *_: list(events.pop(0))),
            patch.object(fill, "get_sessid", return_value="sid"),
            patch.object(fill, "login", side_effect=lambda *a: self.fill_logins.append(a)),
            patch.object(fill, "is_login_successful", return_value=login_ok),
            patch.object(fill.random, "random", return_value=0.5),  # no dashboard visit
            patch.object(fill.time, "sleep"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_fillaseat_rejected_login_backs_off_and_raises(self):
        self.fill_setup(events=[[], [], []], login_ok=False)

        with self.assertRaisesRegex(Exception, "rejected"):
            self.fill.scrape_fillaseat()
        with self.assertRaisesRegex(Exception, "on hold"):
            self.fill.scrape_fillaseat()

        self.assertEqual(len(self.fill_logins), 1)

    def test_fillaseat_skips_events_without_id_or_name(self):
        events = [[{"e": "201", "s": "Good"}, {"s": "No ID"}, {"e": "N/A", "s": "Bad ID"}, {"e": "202"}]]
        self.fill_setup(events=events, current={})

        new_shows, _ = self.fill.scrape_fillaseat()

        self.assertEqual(set(new_shows), {"201"})
        self.assertEqual(self.fill.db.current_shows.keys(), {"201"})

    def test_fillaseat_database_failure_raises_before_alerting(self):
        self.fill_setup(events=[[{"e": "201", "s": "Show"}]])
        self.fill.db.fail_on = {"existing_shows"}

        with self.assertRaises(RuntimeError):
            self.fill.scrape_fillaseat()
        self.assertEqual(self.fill.db.operations, [])

    def test_fillaseat_held_scrape_returns_none(self):
        self.fill_setup(events=[[{"e": "201", "s": "Show"}]],
                        current={str(n): {} for n in range(300, 310)})
        self.fill.login_backoff.succeeded()  # skip the re-login on a short list

        new_shows, alert = self.fill.scrape_fillaseat()

        self.assertIsNone(new_shows)
        self.assertIn("dropped", alert)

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
