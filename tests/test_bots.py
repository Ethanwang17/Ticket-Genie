"""Tests for the two bots' scrape cycles: sessions and logins, pagination,
database failures, alert retries and failure messages.

The bot modules are loaded with an in-memory database, and every network
boundary (the sites, Discord, Pushover) is replaced, so nothing is contacted.
"""

import ast
import asyncio
import importlib.util
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

from show_tracker import ShowTracker
from tests.support import FakeTrackingDB

TEST_DIR = Path(__file__).parent
ROOT = TEST_DIR.parent


class FakeResponse:
    def __init__(self, text="", status_code=200):
        self.text = text
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"status {self.status_code}")


def shows_page(*ids):
    return FakeResponse("".join(f'<h1><a href="./tickets/view/?showid={n}">Show {n}</a></h1>' for n in ids))


LOGIN_FORM = FakeResponse('<form><input type="password" name="password"></form>')
EMPTY_PAGE = FakeResponse("<div>No shows</div>")
SHOWS_PAGE = shows_page(101, 102)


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
    """Import one bot with an in-memory database in place of Supabase."""
    module_name = f"test_{filename.replace('.py', '')}"
    fake_supabase = types.ModuleType("supabase_client")
    fake_supabase.SupabaseDB = FakeTrackingDB
    with patch.dict(sys.modules, {"supabase_client": fake_supabase}):
        spec = importlib.util.spec_from_file_location(module_name, ROOT / filename)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


class BotTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        env = patch.dict(os.environ, {"HOUSESEATS_DISCORD_CHANNEL_ID": "1", "FILLASEAT_DISCORD_CHANNEL_ID": "1"})
        env.start()
        cls.addClassCleanup(env.stop)
        cls.house = load_bot_module("house_seats_bot.py")
        cls.fill = load_bot_module("fill_a_seat_bot.py")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        sleep = patch("time.sleep")
        sleep.start()
        self.addCleanup(sleep.stop)


class HouseSeatsTests(BotTestCase):
    def setUp(self):
        super().setUp()
        h = self.house
        h.session = None
        h.db = FakeTrackingDB()
        h.tracker = ShowTracker(h.db, "houseseats", "HouseSeats")
        h.performance_tracker = h.PerformanceTracker(h.db, "houseseats", "HouseSeats")
        h.login_backoff = h.LoginBackoff("HouseSeats")
        h.failure_alerts = h.FailureAlerts("HouseSeats")
        h.HOUSESEATS_COOKIES_PATH = os.path.join(self.tmp.name, "cookies.json")
        # Most tests use a one-page list; the paging tests set this themselves
        h.houseseats_paging = False
        h.houseseats_page_size = 100
        h.houseseats_paging_checked_at = None
        self.notified, self.messages = [], []
        self.deliver = True
        # Date checks have their own tests; here they would use up the scripted replies
        no_dates = patch.object(h, "refresh_dates", return_value={})
        no_dates.start()
        self.addCleanup(no_dates.stop)

    def seed(self, *ids):
        for show_id in ids:
            self.house.db.seed("houseseats", str(show_id))

    def run_cycles(self, sessions, count):
        async def fake_notify(pending):
            self.notified.append(set(pending))
            return set(pending) if self.deliver else set()

        async def fake_send(message_text=None, embeds=None):
            self.messages.append(message_text)
            return True

        with patch.object(self.house.requests, "Session", side_effect=sessions) as make_session, \
                patch.object(self.house, "notify_users_about_new_shows", fake_notify), \
                patch.object(self.house, "send_discord_message", fake_send):
            for _ in range(count):
                asyncio.run(self.house.run_houseseats_cycle())
        return make_session

    # --- Sessions and logins ---

    def test_login_timeout_finishes_cycle_and_a_later_cycle_recovers(self):
        session = ScriptedSession(
            gets=[LOGIN_FORM, LOGIN_FORM, SHOWS_PAGE],
            posts=[requests.Timeout("login timed out"), FakeResponse()],
        )
        self.run_cycles([session], 2)
        self.assertEqual(len(session.posts_made), 2)
        self.assertEqual(self.notified, [{"101", "102"}])
        self.assertTrue(all(t == self.house.HTTP_TIMEOUT for t in session.timeouts))

    def test_saved_session_is_reused_without_logging_in(self):
        session = ScriptedSession(gets=[SHOWS_PAGE] * 3)
        make_session = self.run_cycles([session], 3)
        self.assertEqual(make_session.call_count, 1)
        self.assertEqual(session.posts_made, [])

    def test_expired_session_logs_in_once_and_saves_cookies(self):
        session = ScriptedSession(gets=[LOGIN_FORM, SHOWS_PAGE, SHOWS_PAGE], posts=[FakeResponse()])
        self.run_cycles([session], 2)
        self.assertEqual(len(session.posts_made), 1)
        self.assertTrue(os.path.exists(self.house.HOUSESEATS_COOKIES_PATH))

    def test_rejected_login_backs_off_instead_of_retrying_every_cycle(self):
        session = ScriptedSession(gets=[LOGIN_FORM] * 4, posts=[FakeResponse()])
        self.run_cycles([session], 3)
        self.assertEqual(len(session.posts_made), 1)
        self.assertEqual(self.house.login_backoff.failures, 1)
        self.assertFalse(os.path.exists(self.house.HOUSESEATS_COOKIES_PATH))

    def test_empty_list_soon_after_login_does_not_log_in_again(self):
        self.seed(101, 102)
        session = ScriptedSession(gets=[LOGIN_FORM, SHOWS_PAGE, EMPTY_PAGE], posts=[FakeResponse()])
        self.run_cycles([session], 2)
        self.assertEqual(len(session.posts_made), 1)

    def test_empty_scrape_after_login_changes_nothing_and_warns_once(self):
        self.seed(900)
        session = ScriptedSession(gets=[LOGIN_FORM, EMPTY_PAGE], posts=[FakeResponse()])
        self.run_cycles([session], 1)
        row = self.house.db.row("houseseats", "900")
        self.assertEqual((row["status"], row["missing_scans"]), ("listed", 0))
        self.assertEqual(self.notified, [])
        self.assertEqual(len(self.messages), 1)

    # --- Pagination ---

    def test_first_cycle_finds_shows_on_later_pages(self):
        session = ScriptedSession(gets=[shows_page(1, 2, 3), shows_page(4)])
        self.house.houseseats_paging = None
        self.run_cycles([session], 1)
        self.assertTrue(self.house.houseseats_paging)
        self.assertEqual(self.notified, [{"1", "2", "3", "4"}])
        self.assertIn("start=3", session.urls[1])

    def test_unpaged_list_is_probed_once_then_left_alone(self):
        # The endpoint ignores start= and sends the same list again
        session = ScriptedSession(gets=[SHOWS_PAGE] * 3)
        self.house.houseseats_paging = None
        self.run_cycles([session], 2)
        self.assertFalse(self.house.houseseats_paging)
        self.assertEqual(len(session.urls), 3)  # page 1 + probe, then page 1 only

    def test_unpaged_list_is_checked_again_when_it_grows(self):
        session = ScriptedSession(gets=[shows_page(1, 2, 3)] * 2)
        self.house.houseseats_page_size = 2
        self.run_cycles([session], 1)
        self.assertEqual(len(session.urls), 2)  # page 1 + a fresh check
        self.assertEqual(self.house.houseseats_page_size, 3)

    def test_unpaged_list_is_probed_again_after_the_interval_even_if_it_did_not_grow(self):
        # A full first page stays the same size while a second page appears
        h = self.house
        h.houseseats_page_size = 2
        h.houseseats_paging_checked_at = time.monotonic()
        recent = ScriptedSession(gets=[shows_page(1, 2)])
        self.run_cycles([recent], 1)
        self.assertEqual(len(recent.urls), 1)  # too soon to look again
        self.assertFalse(h.houseseats_paging)

        h.houseseats_paging_checked_at = time.monotonic() - h.HOUSESEATS_REPROBE_SECONDS - 1
        h.session = None
        session = ScriptedSession(gets=[shows_page(1, 2), shows_page(3), shows_page(3)])
        self.run_cycles([session], 1)
        self.assertTrue(h.houseseats_paging)
        self.assertEqual(self.notified, [{"1", "2"}, {"3"}])  # the show on page two is picked up
        self.assertIn("start=2", session.urls[1])

    def test_reprobe_that_finds_no_second_page_restarts_the_interval(self):
        h = self.house
        h.houseseats_page_size = 2
        h.houseseats_paging_checked_at = time.monotonic() - h.HOUSESEATS_REPROBE_SECONDS - 1
        session = ScriptedSession(gets=[shows_page(1, 2)] * 3)
        self.run_cycles([session], 2)
        self.assertFalse(h.houseseats_paging)
        self.assertEqual(len(session.urls), 3)  # page 1 + probe, then page 1 only

    # --- Database failures ---

    def test_database_failure_sends_no_alerts_and_writes_nothing(self):
        self.house.db.fail_on = {"get_listed_shows"}
        self.run_cycles([ScriptedSession(gets=[SHOWS_PAGE])], 1)
        self.assertEqual(self.notified, [])
        self.assertEqual(self.house.db.saved_rows, [])

    def test_show_request_failure_writes_nothing(self):
        session = ScriptedSession(gets=[FakeResponse(status_code=502)])
        self.run_cycles([session], 1)
        self.assertEqual(self.house.db.saved_rows, [])
        self.assertEqual(session.timeouts, [self.house.HTTP_TIMEOUT])

    # --- Alert delivery ---

    def test_undelivered_alert_is_retried_next_cycle(self):
        self.seed(101)
        self.deliver = False
        session = ScriptedSession(gets=[SHOWS_PAGE] * 3)
        self.run_cycles([session], 2)
        self.assertEqual(self.notified, [{"102"}, {"102"}])

    def test_delivered_alert_is_not_sent_again(self):
        self.seed(101)
        self.run_cycles([ScriptedSession(gets=[SHOWS_PAGE] * 2)], 2)
        self.assertEqual(self.notified, [{"102"}])

    def test_mark_alerted_failure_keeps_alert_pending(self):
        self.seed(101)
        self.house.db.fail_on = {"mark_alerted"}
        self.run_cycles([ScriptedSession(gets=[SHOWS_PAGE] * 2)], 2)
        self.assertEqual(self.notified, [{"102"}, {"102"}])

    def test_failure_while_sending_keeps_alerts_pending(self):
        self.seed(101)

        async def broken_notify(pending):
            raise RuntimeError("discord down")

        with patch.object(self.house.requests, "Session", return_value=ScriptedSession(gets=[SHOWS_PAGE])), \
                patch.object(self.house, "notify_users_about_new_shows", broken_notify), \
                patch.object(self.house, "send_discord_message", lambda **_: asyncio.sleep(0, True)):
            asyncio.run(self.house.run_houseseats_cycle())

        self.assertTrue(self.house.db.row("houseseats", "102")["alert_pending"])
        self.assertEqual(self.house.failure_alerts.consecutive_failures, 1)

    # --- Loop guard and heartbeat ---

    def run_loop_once(self, iteration):
        beats = []
        with patch.object(self.house, "scraping_task_iteration", iteration), \
                patch.object(self.house.heartbeat, "beat", side_effect=lambda up, msg: beats.append((up, msg))), \
                patch.object(self.house, "send_discord_message", lambda **_: asyncio.sleep(0, True)):
            asyncio.run(self.house.scraping_task.coro())
        return beats

    def test_loop_survives_an_unexpected_error_and_still_beats(self):
        async def boom():
            raise RuntimeError("unexpected")

        beats = self.run_loop_once(boom)
        self.assertEqual(beats, [(True, "OK")])  # one failure is not yet an outage
        self.assertEqual(self.house.failure_alerts.consecutive_failures, 1)

    def test_heartbeat_reports_down_once_the_bot_is_failing(self):
        async def boom():
            raise RuntimeError("unexpected")

        for _ in range(2):
            self.run_loop_once(boom)
        beats = self.run_loop_once(boom)
        self.assertFalse(beats[0][0])
        self.assertIn("unexpected", beats[0][1])

    def test_date_alerts_are_sent_and_their_performances_marked(self):
        self.seed(101, 102)
        self.house.db.seed_performance("houseseats", "5001", "101", alert_pending=True)
        date_alert = {"101": {"name": "Show 101", "url": "u", "image_url": None, "reason": "dates",
                              "dates": ["Fri Dec 18, 8:00 PM"], "performance_ids": ["5001"]}}
        with patch.object(self.house, "refresh_dates", return_value=date_alert):
            self.run_cycles([ScriptedSession(gets=[SHOWS_PAGE])], 1)
        self.assertEqual(self.notified, [{"101"}])
        self.assertFalse(self.house.db.performance("houseseats", "5001")["alert_pending"])

    def test_show_page_fetch_parses_dates_and_skips_login_pages(self):
        page = FakeResponse((TEST_DIR / "fixtures" / "houseseats_show_multi.html").read_text())
        session = ScriptedSession(gets=[page, LOGIN_FORM])
        with patch.object(self.house, "get_session", return_value=session):
            self.assertEqual(len(self.house.fetch_show_performances("8919")), 6)
            self.assertIsNone(self.house.fetch_show_performances("8919"))
        self.assertIn("showid=8919", session.urls[0])
        self.assertEqual(session.timeouts, [self.house.HTTP_TIMEOUT] * 2)

    # --- Failure messages ---

    def test_repeated_failures_alert_once_then_report_recovery(self):
        self.seed(101, 102)
        session = ScriptedSession(gets=[FakeResponse(status_code=502)] * 5 + [SHOWS_PAGE])
        self.run_cycles([session], 6)
        self.assertEqual(len(self.messages), 2)
        self.assertIn("is failing", self.messages[0])
        self.assertIn("recovered", self.messages[1])

    def test_single_failure_posts_nothing(self):
        self.seed(101, 102)
        session = ScriptedSession(gets=[FakeResponse(status_code=502), SHOWS_PAGE])
        self.run_cycles([session], 2)
        self.assertEqual(self.messages, [])


class FillASeatTests(BotTestCase):
    def setUp(self):
        super().setUp()
        f = self.fill
        f.db = FakeTrackingDB()
        f.tracker = ShowTracker(f.db, "fillaseat", "FillASeat")
        f.performance_tracker = f.PerformanceTracker(f.db, "fillaseat", "FillASeat")
        f.login_backoff = f.LoginBackoff("FillASeat")
        f.COOKIES_PATH = os.path.join(self.tmp.name, "fill_cookies.json")
        self.logins = []

    def test_image_check_does_not_use_the_logged_in_session(self):
        with patch.object(self.fill.requests, "head", return_value=FakeResponse(status_code=200)) as head:
            self.assertTrue(self.fill.image_is_available("https://images.example.invalid/a.jpg"))
        head.assert_called_once()
        self.assertNotIn("cookies", head.call_args.kwargs)

    def script(self, events, login_ok=True):
        f = self.fill
        for p in (
            patch.object(f, "fetch_events", side_effect=lambda *_: list(events.pop(0))),
            patch.object(f, "get_sessid", return_value="sid"),
            patch.object(f, "login", side_effect=lambda *a: self.logins.append(a)),
            patch.object(f, "is_login_successful", return_value=login_ok),
            patch.object(f.random, "random", return_value=0.5),  # no dashboard visit
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_rejected_login_backs_off_and_raises(self):
        self.script([[], [], []], login_ok=False)
        with self.assertRaisesRegex(Exception, "rejected"):
            self.fill.scrape_fillaseat()
        with self.assertRaisesRegex(Exception, "on hold"):
            self.fill.scrape_fillaseat()
        self.assertEqual(len(self.logins), 1)

    def test_events_without_id_or_name_are_skipped(self):
        self.script([[{"e": "201", "s": "Good"}, {"s": "No ID"}, {"e": "N/A", "s": "Bad ID"}, {"e": "202"}]])
        pending, _ = self.fill.scrape_fillaseat()
        self.assertEqual(set(pending), {"201"})

    def test_database_failure_raises(self):
        self.script([[{"e": "201", "s": "Show"}]])
        self.fill.db.fail_on = {"get_listed_shows"}
        with self.assertRaises(RuntimeError):
            self.fill.scrape_fillaseat()

    def test_incomplete_scrape_warns_but_still_alerts_new_show(self):
        for n in range(300, 310):
            self.fill.db.seed("fillaseat", str(n))
        self.fill.login_backoff.succeeded()  # skip the re-login on a short list
        self.script([[{"e": "201", "s": "Show"}]])
        pending, warning = self.fill.scrape_fillaseat()
        self.assertIn("dropped", warning)
        self.assertEqual(set(pending), {"201"})


class CommonTests(BotTestCase):
    def test_queue_mode_routes_both_scrapers_without_legacy_delivery(self):
        pending = {"42": {"reason": "new", "occurrence_id": "fixture"}}
        dates = {"43": {"reason": "dates", "performance_ids": ["99"]}}
        for module, site in ((self.house, "houseseats"), (self.fill, "fillaseat")):
            with self.subTest(site=site), patch.dict(os.environ, {"ALERT_DELIVERY_MODE": "queue"}), \
                 patch.object(module, f"scrape_{site}", return_value=(pending, None)), \
                 patch.object(module, "refresh_dates", return_value=dates), \
                 patch.object(module, "deliver_and_mark") as legacy, \
                 patch.object(module, "enqueue_alerts") as enqueue:
                asyncio.get_event_loop().run_until_complete(getattr(module, f"run_{site}_cycle")())
                enqueue.assert_called_once_with(module.db, site, pending, dates)
                legacy.assert_not_called()

    def test_repeated_enqueue_failures_accumulate_and_stop_the_green_heartbeat(self):
        self.addCleanup(asyncio.set_event_loop, asyncio.new_event_loop())  # asyncio.run unsets the loop others use
        pending = {"42": {"reason": "new", "occurrence_id": "fixture"}}
        for module, site, loop in ((self.house, "houseseats", "scraping_task"), (self.fill, "fillaseat", "fillaseat_task")):
            with self.subTest(site=site):
                module.failure_alerts = module.FailureAlerts(module.failure_alerts.site)
                beats, sent = [], []
                with patch.dict(os.environ, {"ALERT_DELIVERY_MODE": "queue"}), \
                     patch.object(module, f"scrape_{site}", return_value=(pending, None)), \
                     patch.object(module, "refresh_dates", return_value={}), \
                     patch.object(module, "enqueue_alerts", side_effect=RuntimeError("rpc broken")), \
                     patch.object(module, f"{loop}_iteration" if loop == "scraping_task" else "fillaseat_task_iteration",
                                  getattr(module, f"run_{site}_cycle")), \
                     patch.object(module.heartbeat, "beat", side_effect=lambda up, msg: beats.append(up)), \
                     patch.object(module, "send_discord_message", lambda *a, **k: sent.append(1) or asyncio.sleep(0, True)):
                    for _ in range(5):
                        asyncio.run(getattr(module, loop).coro())
                self.assertEqual(module.failure_alerts.consecutive_failures, 5)
                self.assertTrue(module.failure_alerts.alerted)
                self.assertEqual(len(sent), 1)  # the existing failure warning went out once
                self.assertEqual(beats[2:], [False, False, False])  # no green heartbeat once it is failing

    def test_handed_off_cycle_resets_the_failure_counter(self):
        self.addCleanup(asyncio.set_event_loop, asyncio.new_event_loop())  # asyncio.run unsets the loop others use
        pending = {"42": {"reason": "new", "occurrence_id": "fixture"}}
        for module, site in ((self.house, "houseseats"), (self.fill, "fillaseat")):
            with self.subTest(site=site):
                module.failure_alerts = module.FailureAlerts(module.failure_alerts.site)
                module.failure_alerts.failure("earlier")
                with patch.dict(os.environ, {"ALERT_DELIVERY_MODE": "queue"}), \
                     patch.object(module, f"scrape_{site}", return_value=(pending, None)), \
                     patch.object(module, "refresh_dates", return_value={}), \
                     patch.object(module, "enqueue_alerts"):
                    asyncio.run(getattr(module, f"run_{site}_cycle")())
                self.assertEqual(module.failure_alerts.consecutive_failures, 0)

    def test_every_scraper_http_call_has_a_timeout(self):
        for filename in ("house_seats_bot.py", "fill_a_seat_bot.py", "bot_common.py"):
            tree = ast.parse((ROOT / filename).read_text())
            request_calls = [
                call for call in ast.walk(tree)
                if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                and call.func.attr in {"get", "post", "head"}
                and isinstance(call.func.value, ast.Name) and call.func.value.id in {"requests", "session"}
            ]
            self.assertTrue(request_calls)
            for call in request_calls:
                self.assertTrue(any(k.arg == "timeout" for k in call.keywords),
                                f"missing timeout in {filename}:{call.lineno}")

    def test_both_bots_send_one_fixed_user_agent(self):
        source = (ROOT / "fill_a_seat_bot.py").read_text() + (ROOT / "house_seats_bot.py").read_text()
        self.assertNotIn("fake_useragent", source)
        self.assertNotIn("Accept-Encoding", source)
        self.assertEqual(self.fill.headers["User-Agent"], self.house.page_headers()["User-Agent"])

    def test_pushover_timeout_is_caught_and_reported_as_not_sent(self):
        for module, token_name in ((self.house, "HOUSESEATS_PUSHOVER_API_TOKEN"),
                                   (self.fill, "FILLASEAT_PUSHOVER_API_TOKEN")):
            with patch.dict(os.environ, {"PUSHOVER_USER_KEY": "user", token_name: "token"}), \
                    patch.object(module.requests, "post", side_effect=requests.Timeout("timed out")) as post:
                self.assertFalse(module.send_pushover_notification("test message"))
            self.assertEqual(post.call_args.kwargs["timeout"], module.HTTP_TIMEOUT)


if __name__ == "__main__":
    unittest.main()
