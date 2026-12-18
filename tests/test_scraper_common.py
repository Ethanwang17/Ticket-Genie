"""Tests for the shared scraper helpers."""

import json
import os
import stat
import tempfile
import unittest
from unittest.mock import patch

import requests

from scraper_common import (
    POLL_MAX_SECONDS, POLL_MIN_SECONDS, FailureAlerts, Heartbeat, LoginBackoff, ShowCountGuard,
    in_scrape_window, is_valid_show_id, load_cookies, save_cookies, next_poll_seconds, scrape_hours,
)


class CookieStorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "cookies.json")

    def test_cookie_scope_survives_a_round_trip(self):
        session = requests.Session()
        session.cookies.set("sid", "fixture", domain="www.example.invalid", path="/account", secure=True)
        save_cookies(session, self.path)
        restored = requests.Session()
        load_cookies(restored, self.path)
        cookie = next(iter(restored.cookies))
        self.assertEqual((cookie.name, cookie.value, cookie.domain, cookie.path, cookie.secure),
                         ("sid", "fixture", "www.example.invalid", "/account", True))
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        self.assertEqual(os.listdir(self.tmp.name), ["cookies.json"])

    def test_old_format_file_is_ignored_without_crashing(self):
        with open(self.path, "w") as f:
            json.dump({"sid": "fixture"}, f)
        session = requests.Session()
        load_cookies(session, self.path)
        self.assertEqual(len(session.cookies), 0)

    def test_expired_cookie_is_not_restored(self):
        with open(self.path, "w") as f:
            json.dump([
                {"name": "old", "value": "x", "domain": "a.example.invalid", "path": "/", "secure": True, "expires": 1},
                {"name": "live", "value": "y", "domain": "a.example.invalid", "path": "/", "secure": True, "expires": None},
            ], f)
        session = requests.Session()
        load_cookies(session, self.path)
        self.assertEqual([c.name for c in session.cookies], ["live"])


class ShowCountGuardTests(unittest.TestCase):
    def test_normal_scrape_is_accepted(self):
        self.assertEqual(ShowCountGuard("t").check(10, 10), (True, None))

    def test_first_scrape_into_empty_table_is_accepted(self):
        self.assertEqual(ShowCountGuard("t").check(5, 0), (True, None))

    def test_empty_scrape_is_never_accepted_and_alerts_once(self):
        guard = ShowCountGuard("t")
        accept, alert = guard.check(0, 10)
        self.assertFalse(accept)
        self.assertIn("0 shows", alert)
        for _ in range(10):
            self.assertEqual(guard.check(0, 10), (False, None))

    def test_large_drop_is_held_then_accepted_when_it_repeats(self):
        guard = ShowCountGuard("t", confirm_cycles=3)
        accept, alert = guard.check(2, 10)
        self.assertFalse(accept)
        self.assertIsNotNone(alert)
        self.assertEqual(guard.check(2, 10), (False, None))
        self.assertEqual(guard.check(2, 10), (True, None))

    def test_one_bad_cycle_then_recovery_resets_the_count(self):
        guard = ShowCountGuard("t", confirm_cycles=2)
        self.assertFalse(guard.check(1, 10)[0])
        self.assertTrue(guard.check(10, 10)[0])
        accept, alert = guard.check(1, 10)
        self.assertFalse(accept)
        self.assertIsNotNone(alert)  # a new run of bad cycles alerts again


class LoginBackoffTests(unittest.TestCase):
    def test_waits_double_and_are_capped(self):
        b = LoginBackoff("t", base_seconds=600, max_seconds=1800)
        b.failed(now=0)
        self.assertFalse(b.can_try(now=599))
        self.assertTrue(b.can_try(now=600))
        b.failed(now=600)
        self.assertFalse(b.can_try(now=1799))
        b.failed(now=1800)
        self.assertTrue(b.can_try(now=1800 + 1800))  # capped at 1800, not 2400

    def test_success_resets(self):
        b = LoginBackoff("t")
        b.failed(now=0)
        b.succeeded(now=10)
        self.assertTrue(b.can_try(now=10))
        self.assertTrue(b.recently_logged_in(now=100))
        self.assertFalse(b.recently_logged_in(now=10 + 1800))


class FailureAlertsTests(unittest.TestCase):
    def test_alerts_on_third_failure_then_reminds_then_recovers(self):
        f = FailureAlerts("t", alert_after_failures=3, alert_after_seconds=10_000, reminder_seconds=3600)
        self.assertIsNone(f.failure("x", now=0))
        self.assertIsNone(f.failure("x", now=150))
        self.assertIn("is failing", f.failure("x", now=300))
        self.assertIsNone(f.failure("x", now=450))
        self.assertIn("still failing", f.failure("x", now=300 + 3600))
        self.assertIn("recovered", f.success(now=4000))
        self.assertIsNone(f.success(now=4100))

    def test_alerts_after_time_even_with_few_failures(self):
        f = FailureAlerts("t", alert_after_failures=3, alert_after_seconds=600)
        self.assertIsNone(f.failure("x", now=0))
        self.assertIsNotNone(f.failure("x", now=700))

    def test_recovery_without_alert_is_silent(self):
        f = FailureAlerts("t")
        f.failure("x", now=0)
        self.assertIsNone(f.success(now=100))


class ShowIdTests(unittest.TestCase):
    def test_only_numeric_ids_are_valid(self):
        self.assertTrue(is_valid_show_id("1234"))
        for bad in ("N/A", "", None, "12a", "1,2"):
            self.assertFalse(is_valid_show_id(bad))


class ScrapeHoursTests(unittest.TestCase):
    def hours(self, env):
        with patch.dict(os.environ, env, clear=False):
            for key in ("SCRAPE_START_HOUR", "SCRAPE_END_HOUR"):
                if key not in env:
                    os.environ.pop(key, None)
            return scrape_hours(), [h for h in range(24) if in_scrape_window(h)]

    def test_default_is_6am_to_5pm(self):
        bounds, hours = self.hours({})
        self.assertEqual(bounds, (6, 17))
        self.assertEqual(hours, list(range(6, 17)))

    def test_all_day(self):
        _, hours = self.hours({"SCRAPE_START_HOUR": "0", "SCRAPE_END_HOUR": "24"})
        self.assertEqual(hours, list(range(24)))

    def test_invalid_values_fall_back_to_default(self):
        for env in ({"SCRAPE_START_HOUR": "x"}, {"SCRAPE_START_HOUR": "18", "SCRAPE_END_HOUR": "6"}):
            self.assertEqual(self.hours(env)[0], (6, 17))


class HeartbeatTests(unittest.TestCase):
    def test_no_url_means_no_request(self):
        with patch.dict(os.environ, {}, clear=False), patch("scraper_common.requests.get") as get:
            os.environ.pop("TEST_HEARTBEAT_URL", None)
            Heartbeat("t", "TEST_HEARTBEAT_URL").beat()
        get.assert_not_called()

    def test_pings_push_url_without_its_query_string(self):
        url = "http://kuma:3001/api/push/abc?status=up&msg=OK&ping="
        with patch.dict(os.environ, {"TEST_HEARTBEAT_URL": url}), patch("scraper_common.requests.get") as get:
            Heartbeat("t", "TEST_HEARTBEAT_URL").beat(up=False, message="failing: x")
        args, kwargs = get.call_args
        self.assertEqual(args[0], "http://kuma:3001/api/push/abc")
        self.assertEqual(kwargs["params"]["status"], "down")
        self.assertEqual(kwargs["params"]["msg"], "failing: x")
        self.assertIn("timeout", kwargs)

    def test_ping_failure_never_raises_and_logs_once(self):
        beat = Heartbeat("t", "TEST_HEARTBEAT_URL")
        with patch.dict(os.environ, {"TEST_HEARTBEAT_URL": "http://kuma/api/push/x"}), \
                patch("scraper_common.requests.get", side_effect=OSError("down")), \
                self.assertLogs("scraper_common", level="WARNING") as logs:
            beat.beat()
            beat.beat()
        self.assertEqual(len(logs.records), 1)


class FailureStateTests(unittest.TestCase):
    def test_alerted_and_last_error_follow_the_failure_run(self):
        f = FailureAlerts("t", alert_after_failures=2)
        f.failure("boom", now=0)
        self.assertFalse(f.alerted)
        f.failure("boom 2", now=1)
        self.assertTrue(f.alerted)
        self.assertEqual(f.last_error, "boom 2")
        f.success(now=2)
        self.assertFalse(f.alerted)
        self.assertIsNone(f.last_error)


class PollIntervalTests(unittest.TestCase):
    def test_each_wait_is_drawn_fresh_within_bounds(self):
        waits = {next_poll_seconds() for _ in range(50)}
        self.assertGreater(len(waits), 1)
        self.assertTrue(all(POLL_MIN_SECONDS <= w <= POLL_MAX_SECONDS for w in waits))


if __name__ == "__main__":
    unittest.main()
