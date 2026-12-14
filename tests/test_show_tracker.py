"""Tests for the new/back/gone rules in show_tracker.ShowTracker."""

import unittest
from datetime import datetime, timedelta, timezone

from show_tracker import BACK_REALERT_MIN_SECONDS, GONE_AFTER_SECONDS, ShowTracker
from tests.support import FakeTrackingDB, shows

T0 = datetime(2026, 12, 4, 18, 0, tzinfo=timezone.utc)
SITE = "houseseats"


def at(minutes):
    return T0 + timedelta(minutes=minutes)


class ShowTrackerTests(unittest.TestCase):
    def setUp(self):
        self.db = FakeTrackingDB()
        for show_id in ("1", "2", "3", "4"):
            self.db.seed(SITE, show_id)
        self.tracker = ShowTracker(self.db, SITE, "HouseSeats")

    def scan(self, ids, minutes):
        return self.tracker.record_scrape(shows(*ids), now=at(minutes))

    def pending(self):
        return self.tracker.pending_alerts()

    # --- new shows ---

    def test_never_seen_show_is_pending_as_new(self):
        self.scan(["1", "2", "3", "4", "5"], 0)
        self.assertEqual({k: v["reason"] for k, v in self.pending().items()}, {"5": "new"})

    def test_listed_shows_produce_no_alerts(self):
        self.scan(["1", "2", "3", "4"], 0)
        self.assertEqual(self.pending(), {})

    def test_name_change_updates_row_without_alerting(self):
        renamed = shows("1", "2", "3", "4")
        renamed["1"]["name"] = "Renamed"
        self.tracker.record_scrape(renamed, now=at(0))
        self.assertEqual(self.db.row(SITE, "1")["name"], "Renamed")
        # The tracker only records the title. Whether it is a different listing
        # (a reused show ID) is decided by the database trigger from migration
        # 004, so the rows sent never carry listing identity columns.
        self.assertEqual(self.pending(), {})
        sent = self.db.saved_rows[-1][0]
        self.assertFalse({key for key in sent if key.startswith("listing_")})

    def test_first_seen_date_is_never_sent(self):
        self.scan(["1", "2", "3", "4", "9"], 0)  # FakeTrackingDB asserts on it

    def test_row_added_by_old_code_after_migration_is_not_reannounced(self):
        # Migration defaults: status 'gone', never seen or alerted by the tracker
        self.db.seed(SITE, "7", status="gone", last_seen_at=None, last_alerted_at=None)
        self.scan(["1", "2", "3", "4", "7"], 0)
        self.assertEqual(self.pending(), {})
        self.assertEqual(self.db.row(SITE, "7")["status"], "listed")

    def test_show_gone_since_before_migration_alerts_as_back(self):
        self.db.seed(SITE, "8", status="gone", last_seen_at=None,
                     last_alerted_at="2025-06-01T00:00:00+00:00")
        self.scan(["1", "2", "3", "4", "8"], 0)
        self.assertEqual({k: v["reason"] for k, v in self.pending().items()}, {"8": "back"})

    # --- gone and back ---

    def test_blip_of_one_scan_is_not_an_alert(self):
        self.scan(["1", "2", "3"], 0)
        self.assertEqual(self.db.row(SITE, "4")["status"], "listed")
        self.scan(["1", "2", "3", "4"], 3)
        self.assertEqual(self.pending(), {})
        self.assertEqual(self.db.row(SITE, "4")["missing_scans"], 0)

    def test_gone_needs_both_three_scans_and_fifteen_minutes(self):
        for minute in (0, 2, 4):
            self.scan(["1", "2", "3"], minute)
        self.assertEqual(self.db.row(SITE, "4")["status"], "listed")  # 3 scans but only 4 min
        self.scan(["1", "2", "3"], GONE_AFTER_SECONDS // 60)
        self.assertEqual(self.db.row(SITE, "4")["status"], "gone")

    def make_gone(self, show_id="4", start=0):
        for minute in (start, start + 5, start + 10, start + 15):
            self.scan([i for i in ("1", "2", "3", "4") if i != show_id], minute)
        self.assertEqual(self.db.row(SITE, show_id)["status"], "gone")

    def test_gone_show_that_returns_is_pending_as_back(self):
        self.make_gone()
        self.scan(["1", "2", "3", "4"], 30)
        self.assertEqual({k: v["reason"] for k, v in self.pending().items()}, {"4": "back"})
        self.assertEqual(self.db.row(SITE, "4")["status"], "listed")

    def test_back_within_an_hour_of_last_alert_is_not_realerted(self):
        self.db.row(SITE, "4")["last_alerted_at"] = at(0).isoformat()
        self.make_gone()
        self.scan(["1", "2", "3", "4"], BACK_REALERT_MIN_SECONDS // 60 - 1)
        self.assertEqual(self.pending(), {})

    # --- incomplete scrapes ---

    def test_empty_scrape_marks_nothing_missing_and_warns(self):
        warning = self.scan([], 0)
        self.assertIn("0 shows", warning)
        self.assertTrue(all(r["missing_scans"] == 0 for r in self.db.tables[SITE].values()))

    def seed_six(self):
        for show_id in ("5", "6"):
            self.db.seed(SITE, show_id)

    def test_partial_scrape_still_alerts_new_shows_but_ignores_absences(self):
        self.seed_six()
        warning = self.scan(["1", "9"], 0)  # 2 shows against 6 listed: looks incomplete
        self.assertIn("dropped", warning)
        self.assertEqual(set(self.pending()), {"9"})
        self.assertEqual(self.db.row(SITE, "6")["missing_scans"], 0)

    def test_repeated_partial_scrape_is_trusted_on_the_third_cycle(self):
        self.seed_six()
        self.assertIsNotNone(self.scan(["1"], 0))
        self.scan(["1"], 2)
        self.assertEqual(self.db.row(SITE, "6")["missing_scans"], 0)
        self.scan(["1"], 4)
        self.assertEqual(self.db.row(SITE, "6")["missing_scans"], 1)

    # --- delivery tracking and restarts ---

    def test_undelivered_alert_stays_pending_across_cycles_and_restarts(self):
        self.scan(["1", "2", "3", "4", "5"], 0)
        restarted = ShowTracker(self.db, SITE, "HouseSeats")
        restarted.record_scrape(shows("1", "2", "3", "4", "5"), now=at(3))
        self.assertEqual(set(restarted.pending_alerts()), {"5"})

    def test_marking_alerted_clears_pending(self):
        self.scan(["1", "2", "3", "4", "5"], 0)
        self.tracker.mark_alerted({"5"}, now=at(1))
        self.assertEqual(self.pending(), {})
        self.assertEqual(self.db.row(SITE, "5")["last_alerted_at"], at(1).isoformat())

    def test_gone_counting_survives_a_restart(self):
        for minute in (0, 5):
            self.scan(["1", "2", "3"], minute)
        restarted = ShowTracker(self.db, SITE, "HouseSeats")
        restarted.record_scrape(shows("1", "2", "3"), now=at(15))
        self.assertEqual(self.db.row(SITE, "4")["status"], "gone")

    # --- database failures ---

    def test_read_failure_raises_and_saves_nothing(self):
        for name in ("get_listed_shows", "get_shows"):
            self.db.fail_on = {name}
            with self.assertRaises(RuntimeError):
                self.scan(["1", "2", "3", "4", "5"], 0)
        self.assertEqual(self.db.saved_rows, [])

    def test_failed_save_leaves_no_pending_alert(self):
        self.db.fail_on = {"save_shows"}
        with self.assertRaises(RuntimeError):
            self.scan(["1", "2", "3", "4", "5"], 0)
        self.db.fail_on = set()
        self.assertEqual(self.pending(), {})
        self.scan(["1", "2", "3", "4", "5"], 3)  # next good cycle still catches it
        self.assertEqual(set(self.pending()), {"5"})


if __name__ == "__main__":
    unittest.main()
