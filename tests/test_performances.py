"""Tests for performance dates: parsing real (trimmed) show pages, the
rotation that finds new dates, and dates in alerts."""

import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import discord

import alerts
from performances import (
    Performance, PerformanceTracker, date_labels, parse_fillaseat_performances,
    parse_houseseats_performances, refresh_dates,
)
from tests.support import FakeTrackingDB

FIXTURES = Path(__file__).parent / "fixtures"
SITE = "houseseats"


def fixture(name):
    return (FIXTURES / name).read_text()


class ParserTests(unittest.TestCase):
    def test_house_seats_multi_date_page(self):
        perfs = parse_houseseats_performances(fixture("houseseats_show_multi.html"), today=date(2026, 12, 8))
        self.assertEqual(len(perfs), 6)
        self.assertEqual(perfs[0], Performance("204506", datetime(2026, 12, 10, 19, 0), "Thu Dec 10, 7:00 PM"))
        self.assertEqual(len({p.id for p in perfs}), 6)
        self.assertTrue(all(p.starts_at for p in perfs))

    def test_house_seats_single_date_page(self):
        perfs = parse_houseseats_performances(fixture("houseseats_show_single.html"), today=date(2026, 12, 8))
        self.assertEqual(perfs, [Performance("204698", datetime(2026, 12, 8, 18, 0), "Tue Dec 8, 6:00 PM")])

    def test_house_seats_year_rolls_over_in_december(self):
        page = fixture("houseseats_show_single.html").replace("Dec 8th", "Jan 3rd")
        perfs = parse_houseseats_performances(page, today=date(2026, 12, 20))
        self.assertEqual(perfs[0].starts_at, datetime(2027, 1, 3, 18, 0))

    def test_house_seats_date_without_ticket_menu_is_skipped(self):
        page = fixture("houseseats_show_single.html").replace("showEventid", "noEvent")
        self.assertEqual(parse_houseseats_performances(page), [])

    def test_fillaseat_event_page(self):
        perfs = parse_fillaseat_performances(fixture("fillaseat_event_multi.html"))
        self.assertEqual([p.id for p in perfs], ["90098", "90099", "90100", "90101"])
        self.assertEqual(perfs[0].starts_at, datetime(2026, 12, 10, 19, 0))
        self.assertEqual(perfs[3].label, "Sun Dec 13, 7:00 PM")

    def test_unknown_text_is_kept_as_the_label(self):
        page = '<a href="event_info.php?pid=1"><div class="time-note">Sometime soon</div>'
        self.assertEqual(parse_fillaseat_performances(page), [Performance("1", None, "Sometime soon")])

    def test_date_labels_skip_past_sort_and_shorten(self):
        perfs = [Performance(str(d), datetime(2026, 12, d, 20), f"Dec {d}") for d in (12, 5, 10, 11, 13, 14, 15, 16)]
        self.assertEqual(date_labels(perfs, limit=3, now=datetime(2026, 12, 9)),
                         ["Dec 10", "Dec 11", "Dec 12", "+4 more"])


def perf(pid, day=20):
    return Performance(pid, datetime(2099, 12, day, 20, 0), f"Dec {day}")


class RefreshDatesTests(unittest.TestCase):
    def setUp(self):
        self.db = FakeTrackingDB()
        for show_id in ("1", "2", "3"):
            self.db.seed(SITE, show_id)
        self.tracker = PerformanceTracker(self.db, SITE, "HouseSeats", shows_per_cycle=2)
        self.pages = {"1": [perf("a")], "2": [perf("b")], "3": [perf("c")]}
        self.fetched = []

    def fetch(self, show_id):
        self.fetched.append(show_id)
        return self.pages.get(show_id)

    def refresh(self, pending=None):
        return refresh_dates(self.tracker, pending or {}, self.fetch)

    def test_first_check_is_a_silent_baseline(self):
        alerts_ = self.refresh()
        self.assertEqual(alerts_, {})
        self.assertEqual(len(self.fetched), 2)
        self.assertEqual(self.db.get_pending_performances(SITE), [])

    def test_rotation_covers_every_show_oldest_first(self):
        self.refresh()
        self.refresh()
        self.assertEqual(sorted(set(self.fetched)), ["1", "2", "3"])

    def test_new_date_on_a_checked_show_becomes_an_alert(self):
        self.refresh()
        self.refresh()  # every show now has a baseline
        self.pages["1"] = [perf("a"), perf("a2", day=21)]
        self.fetched.clear()
        alerts_ = {}
        for _ in range(2):  # within two cycles show 1 comes round again
            alerts_.update(self.refresh())
        self.assertEqual(list(alerts_), ["1"])
        self.assertEqual(alerts_["1"]["reason"], "dates")
        self.assertEqual(alerts_["1"]["performance_ids"], ["a2"])
        self.assertEqual(alerts_["1"]["dates"], ["Dec 21"])

    def test_alerted_show_gets_its_dates_silently(self):
        pending = {"3": {"name": "Show 3", "url": "u", "image_url": None, "reason": "new"}}
        self.refresh(pending)
        self.assertEqual(pending["3"]["dates"], ["Dec 20"])
        self.assertEqual(self.db.get_pending_performances(SITE), [])
        self.assertNotIn("3", self.fetched[1:])  # not fetched again in the same cycle

    def test_logged_out_page_is_skipped_without_marking_checked(self):
        self.pages = {}
        self.refresh()
        self.assertIsNone(self.db.row(SITE, "1").get("dates_checked_at"))

    def test_failing_shows_do_not_starve_the_rest_of_the_rotation(self):
        self.pages = {"3": [perf("c")]}  # shows 1 and 2 always fail
        for _ in range(3):
            self.refresh()
        self.assertEqual(set(self.fetched), {"1", "2", "3"})
        self.assertIsNotNone(self.db.row(SITE, "3")["dates_checked_at"])
        # A failed show gets no baseline and no alert
        self.assertIsNone(self.db.row(SITE, "1").get("dates_checked_at"))
        self.assertEqual(self.db.get_pending_performances(SITE), [])

    def test_failing_show_is_retried_after_its_backoff_and_backoff_grows(self):
        self.pages = {}
        self.refresh()  # shows 1 and 2 fail
        self.assertEqual(self.fetched, ["1", "2"])
        first_wait = self.tracker._retry["1"][1]
        self.fetched.clear()
        self.refresh()  # only show 3 is left; 1 and 2 are backing off
        self.assertEqual(self.fetched, ["3"])
        for show_id in ("1", "2"):  # time passes
            not_before, backoff = self.tracker._retry[show_id]
            self.tracker._retry[show_id] = (datetime.now(timezone.utc) - timedelta(seconds=1), backoff)
        self.fetched.clear()
        self.refresh()
        self.assertIn("1", self.fetched)
        self.assertGreater(self.tracker._retry["1"][1], first_wait)

    def test_backoff_never_exceeds_the_cap(self):
        now = datetime.now(timezone.utc)
        for _ in range(20):
            self.tracker.note_failure("1", now)
        self.assertEqual(self.tracker._retry["1"][1], timedelta(hours=1))

    def test_backoff_clears_after_a_successful_check(self):
        self.pages = {}
        self.refresh()
        self.assertIn("1", self.tracker._retry)
        self.pages = {"1": [perf("a")], "2": [perf("b")], "3": [perf("c")]}
        self.tracker._retry["1"] = (datetime.now(timezone.utc) - timedelta(seconds=1), timedelta(minutes=5))
        self.fetched.clear()
        self.refresh()
        self.assertNotIn("1", self.tracker._retry)
        self.assertIsNotNone(self.db.row(SITE, "1")["dates_checked_at"])

    def test_errors_never_escape(self):
        def broken(show_id):
            raise RuntimeError("site down")
        self.assertEqual(refresh_dates(self.tracker, {}, broken), {})
        self.db.fail_on = {"get_shows_due_for_date_check", "get_pending_performances"}
        self.assertEqual(self.refresh(), {})

    def test_past_dates_are_dropped_and_marked(self):
        self.db.seed_performance(SITE, "old", "1", starts_at="2000-01-01T20:00:00", alert_pending=True)
        self.assertEqual(self.refresh(), {})
        self.assertFalse(self.db.performance(SITE, "old")["alert_pending"])

    def test_empty_first_page_does_not_baseline_the_show(self):
        self.pages = {"1": [], "2": [perf("b")], "3": [perf("c")]}
        self.refresh()
        self.assertIsNone(self.db.row(SITE, "1").get("dates_checked_at"))
        self.assertEqual(self.db.get_pending_performances(SITE), [])
        self.pages["1"] = [perf("a"), perf("a2", day=21)]
        self.tracker._retry.clear()
        alerts_ = {}
        for _ in range(2):
            alerts_.update(self.refresh())
        self.assertEqual(alerts_, {})  # the first real page is a silent baseline
        self.assertEqual(self.db.get_pending_performances(SITE), [])
        self.assertIsNotNone(self.db.row(SITE, "1")["dates_checked_at"])

    def test_show_whose_page_stays_empty_is_backed_off_and_others_are_checked(self):
        self.pages = {"1": [], "2": [], "3": [perf("c")]}
        for _ in range(3):
            self.refresh()
        self.assertEqual(self.fetched.count("1"), 1)
        self.assertEqual(self.fetched.count("2"), 1)
        self.assertIsNotNone(self.db.row(SITE, "3")["dates_checked_at"])
        self.assertIsNone(self.db.row(SITE, "1").get("dates_checked_at"))
        self.assertIn("1", self.tracker._retry)

    def test_baselined_show_with_an_empty_page_still_counts_as_checked(self):
        for show_id, day in (("1", "01"), ("2", "02"), ("3", "03")):
            self.db.row(SITE, show_id)["dates_checked_at"] = f"2026-12-{day}T00:00:00+00:00"
        self.db.seed_performance(SITE, "a", "1")
        self.pages = {"1": [], "2": [perf("b")], "3": [perf("c")]}
        self.refresh()
        self.assertNotEqual(self.db.row(SITE, "1")["dates_checked_at"], "2026-12-01T00:00:00+00:00")
        self.assertNotIn("1", self.tracker._retry)

    def test_many_empty_pages_log_a_warning(self):
        self.pages = {"1": [], "2": [], "3": []}
        for show_id in self.pages:  # baselined shows, so an empty page still counts as a check
            self.db.row(SITE, show_id)["dates_checked_at"] = "2026-12-01T00:00:00+00:00"
        with self.assertLogs("performances", level="WARNING") as logs:
            for _ in range(5):
                self.refresh()
        self.assertTrue(any("layout may have changed" in line for line in logs.output))


class DatesInAlertsTests(unittest.TestCase):
    def test_embed_lists_dates_and_title_marks_new_dates(self):
        info = {"name": "Carrot Top", "url": "https://x", "reason": "dates", "dates": ["Wed Dec 9, 8:00 PM"]}
        embed = alerts.alert_embed("898", info, None)
        self.assertTrue(embed.title.startswith("📅 New dates: Carrot Top"))
        self.assertEqual(embed.description, "Wed Dec 9, 8:00 PM")

    def test_embed_without_dates_has_no_description(self):
        embed = alerts.alert_embed("898", {"name": "X", "url": "https://x", "reason": "new"}, None)
        self.assertIsNone(embed.description)

    def test_digest_counts_date_alerts(self):
        shows = {"1": {"name": "A", "url": "u", "reason": "new"},
                 "2": {"name": "B", "url": "u", "reason": "dates", "dates": ["Dec 20"]}}
        embed = alerts.digest_embed("House Seats", shows, discord.Color.red())
        self.assertEqual(embed.title, "House Seats: 1 new, 1 with new dates")
        self.assertIn("Dec 20", embed.fields[1].value)


if __name__ == "__main__":
    unittest.main()


class ReturningDatesTests(unittest.TestCase):
    """A listed, upcoming date that is missing for several checks and then
    reappears is alerted again (House Seats only)."""

    def setUp(self):
        self.db = FakeTrackingDB()
        self.db.seed(SITE, "1")
        self.tracker = PerformanceTracker(self.db, SITE, "HouseSeats", track_returns=True)
        self.db.seed_performance(SITE, "a", "1")
        self.db.seed_performance(SITE, "b", "1")
        self.page = [perf("a"), perf("b")]

    def check(self, now=None):
        self.tracker.record("1", self.page, alert_new=True, now=now)

    def perf_row(self, perf_id):
        return self.db.performance(SITE, perf_id)

    def test_date_back_after_enough_misses_alerts_again(self):
        self.page = [perf("a")]
        for _ in range(3):
            self.check()
        self.assertEqual(self.perf_row("b")["missing_checks"], 3)
        self.page = [perf("a"), perf("b")]
        self.check()
        self.assertTrue(self.perf_row("b")["alert_pending"])
        self.assertEqual(self.perf_row("b")["missing_checks"], 0)
        self.assertIn("first_seen_at", self.perf_row("b"))
        self.assertFalse(self.perf_row("a")["alert_pending"])

    def test_short_gap_is_ignored(self):
        self.page = [perf("a")]
        for _ in range(2):
            self.check()
        self.page = [perf("a"), perf("b")]
        self.check()
        self.assertFalse(self.perf_row("b")["alert_pending"])
        self.assertEqual(self.perf_row("b")["missing_checks"], 0)

    def test_empty_page_never_counts_as_sold_out(self):
        self.page = []
        for _ in range(5):
            self.check()
        self.assertEqual(self.perf_row("a")["missing_checks"], 0)

    def test_recently_alerted_date_waits_out_the_cooldown(self):
        now = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
        self.perf_row("b").update(missing_checks=3, last_alerted_at=(now - timedelta(hours=1)).isoformat())
        self.check(now=now)
        self.assertFalse(self.perf_row("b")["alert_pending"])
        self.assertEqual(self.perf_row("b")["missing_checks"], 0)

    def test_past_dates_are_not_tracked(self):
        self.db.seed_performance(SITE, "old", "1", starts_at="2000-01-01T20:00:00")
        self.page = [perf("a"), perf("b")]
        self.check()
        self.assertEqual(self.perf_row("old")["missing_checks"], 0)

    def test_first_check_and_alerted_shows_do_not_rearm(self):
        self.perf_row("b").update(missing_checks=3)
        self.tracker.record("1", self.page, alert_new=False)
        self.assertFalse(self.perf_row("b")["alert_pending"])

    def test_off_by_default(self):
        tracker = PerformanceTracker(self.db, SITE, "FillASeat")
        self.page = [perf("a")]
        for _ in range(4):
            tracker.record("1", self.page, alert_new=True)
        self.assertEqual(self.perf_row("b")["missing_checks"], 0)

    def test_returned_date_is_delivered_as_an_alert(self):
        self.perf_row("b").update(missing_checks=3)
        self.check()
        alerts_, stale = self.tracker.pending_alerts()
        self.assertEqual(alerts_["1"]["performance_ids"], ["b"])

    def test_back_alert_fetch_resets_counters_so_no_duplicate_follows(self):
        self.perf_row("b").update(missing_checks=3)
        self.tracker.record("1", self.page, alert_new=False)  # the Back alert's own fetch
        self.assertEqual(self.perf_row("b")["missing_checks"], 0)
        self.check()  # the next ordinary check
        self.assertFalse(self.perf_row("b")["alert_pending"])

    def test_silent_fetch_does_not_count_misses(self):
        self.page = [perf("a")]
        self.tracker.record("1", self.page, alert_new=False)
        self.assertEqual(self.perf_row("b")["missing_checks"], 0)

    def test_miss_counter_stops_at_the_threshold(self):
        self.page = [perf("a")]
        for _ in range(6):
            self.check()
        self.assertEqual(self.perf_row("b")["missing_checks"], 3)

    def test_old_pending_date_cannot_expire_a_fresh_return(self):
        old = (datetime.now(timezone.utc) - timedelta(hours=8)).isoformat()
        self.perf_row("a").update(alert_pending=True, first_seen_at=old)
        self.perf_row("b").update(missing_checks=3)
        self.check()
        alerts_, stale = self.tracker.pending_alerts()
        self.assertEqual(alerts_["1"]["performance_ids"], ["b"])
        self.assertEqual(stale, ["a"])

    def test_expired_pending_date_that_returns_is_rearmed(self):
        old = (datetime.now(timezone.utc) - timedelta(hours=8)).isoformat()
        self.perf_row("b").update(alert_pending=True, missing_checks=3, first_seen_at=old)
        self.check()
        self.assertTrue(self.perf_row("b")["alert_pending"])
        self.assertNotEqual(self.perf_row("b")["first_seen_at"], old)
        alerts_, stale = self.tracker.pending_alerts()
        self.assertEqual(alerts_["1"]["performance_ids"], ["b"])
        self.assertEqual(stale, [])

    def test_discarding_stale_pending_does_not_start_a_cooldown(self):
        old = (datetime.now(timezone.utc) - timedelta(hours=7)).isoformat()
        self.perf_row("b").update(alert_pending=True, first_seen_at=old)
        refresh_dates(self.tracker, {}, lambda show_id: None)
        self.assertFalse(self.perf_row("b")["alert_pending"])
        self.assertIsNone(self.perf_row("b")["last_alerted_at"])
        self.assertEqual(self.perf_row("b")["first_seen_at"], old)
        self.page = [perf("a")]
        for _ in range(3):
            self.check()
        self.page = [perf("a"), perf("b")]
        self.check()
        self.assertTrue(self.perf_row("b")["alert_pending"])

    def test_really_alerted_date_is_still_held_by_the_cooldown(self):
        now = datetime.now(timezone.utc)
        self.perf_row("b").update(alert_pending=True, first_seen_at=now.isoformat())
        self.tracker.mark_alerted(["b"], now=now - timedelta(hours=1))
        self.perf_row("b")["missing_checks"] = 3
        self.check(now=now)
        self.assertFalse(self.perf_row("b")["alert_pending"])

    def test_fresh_pending_date_is_not_rearmed(self):
        fresh = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        self.perf_row("b").update(alert_pending=True, missing_checks=3, first_seen_at=fresh)
        self.check()
        self.assertEqual(self.perf_row("b")["first_seen_at"], fresh)


class EmptyFirstBaselineTests(unittest.TestCase):
    def setUp(self):
        self.db = FakeTrackingDB()
        self.db.seed(SITE, "1")
        self.tracker = PerformanceTracker(self.db, SITE, "HouseSeats", shows_per_cycle=2)
        self.page = []

    def check_once(self):
        self.tracker._retry.clear()
        return refresh_dates(self.tracker, {}, lambda show_id: self.page)

    def test_show_empty_three_checks_in_a_row_is_baselined_empty(self):
        for _ in range(2):
            self.check_once()
            self.assertIsNone(self.db.row(SITE, "1").get("dates_checked_at"))
        self.check_once()
        self.assertIsNotNone(self.db.row(SITE, "1")["dates_checked_at"])

    def test_date_opening_after_an_empty_baseline_is_alerted(self):
        for _ in range(3):
            self.check_once()
        self.page = [perf("a")]
        alerts_ = self.check_once()
        self.assertEqual(alerts_["1"]["performance_ids"], ["a"])

    def test_a_populated_page_resets_the_empty_count(self):
        self.check_once()
        self.check_once()
        self.page = [perf("a")]
        self.check_once()  # silent baseline
        self.assertNotIn("1", self.tracker._empty_first)
        self.assertIsNotNone(self.db.row(SITE, "1")["dates_checked_at"])
