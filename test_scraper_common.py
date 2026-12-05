"""Tests for the shared scraper helpers."""

import unittest

from scraper_common import (
    POLL_MAX_SECONDS, POLL_MIN_SECONDS, FailureAlerts, LoginBackoff, ShowCountGuard,
    is_valid_show_id, next_poll_seconds,
)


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


if __name__ == "__main__":
    unittest.main()


class PollIntervalTests(unittest.TestCase):
    def test_each_wait_is_drawn_fresh_within_bounds(self):
        waits = {next_poll_seconds() for _ in range(50)}
        self.assertGreater(len(waits), 1)
        self.assertTrue(all(POLL_MIN_SECONDS <= w <= POLL_MAX_SECONDS for w in waits))
