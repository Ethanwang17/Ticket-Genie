"""Shared test doubles. Nothing here contacts a real service."""

import copy


class FakeTrackingDB:
    """In-memory stand-in for SupabaseDB's show-tracking methods (any site).

    Rows mirror the *_all_shows table after migrations/001_show_tracking.sql.
    Like the real client, a failing method raises: add its name to fail_on."""

    def __init__(self):
        self.tables = {}
        self.fail_on = set()
        self.saved_rows = []

    def _table(self, site):
        return self.tables.setdefault(site, {})

    def _maybe_fail(self, name):
        if name in self.fail_on:
            raise RuntimeError(f"database unavailable ({name})")

    def seed(self, site, show_id, **fields):
        row = {
            "id": show_id, "name": f"Show {show_id}", "url": "u", "image_url": "i",
            "status": "listed", "last_seen_at": None, "missing_scans": 0, "missing_since": None,
            "alert_pending": False, "last_alerted_at": "2026-01-01T00:00:00+00:00",
            "first_seen_date": "2026-01-01T00:00:00+00:00",
        }
        row.update(fields)
        self._table(site)[show_id] = row

    def get_listed_shows(self, site):
        self._maybe_fail("get_listed_shows")
        return {i: copy.deepcopy(r) for i, r in self._table(site).items() if r["status"] == "listed"}

    def get_shows(self, site, show_ids):
        self._maybe_fail("get_shows")
        table = self._table(site)
        return {i: copy.deepcopy(table[i]) for i in show_ids if i in table}

    def save_shows(self, site, rows):
        self._maybe_fail("save_shows")
        self.saved_rows.append(copy.deepcopy(rows))
        table = self._table(site)
        for row in rows:
            assert "first_seen_date" not in row, "first_seen_date must be left to the database"
            stored = table.setdefault(row["id"], {"first_seen_date": "now"})
            stored.update(copy.deepcopy(row))

    def get_pending_alerts(self, site):
        self._maybe_fail("get_pending_alerts")
        return [copy.deepcopy(r) for r in self._table(site).values() if r["alert_pending"]]

    def mark_alerted(self, site, show_ids, alerted_at):
        self._maybe_fail("mark_alerted")
        for show_id in show_ids:
            row = self._table(site)[show_id]
            row["alert_pending"] = False
            row["last_alerted_at"] = alerted_at

    # Performances (see performances.PerformanceTracker)
    def _perfs(self, site):
        return self.tables.setdefault(f"{site}_performances", {})

    def seed_performance(self, site, perf_id, show_id, **fields):
        row = {"id": perf_id, "show_id": show_id, "starts_at": "2099-01-01T20:00:00",
               "label": "Thu Jan 1, 8:00 PM", "alert_pending": False, "last_alerted_at": None, "missing_checks": 0}
        row.update(fields)
        self._perfs(site)[perf_id] = row

    def performance(self, site, perf_id):
        return self._perfs(site)[perf_id]

    def get_shows_due_for_date_check(self, site, limit):
        self._maybe_fail("get_shows_due_for_date_check")
        listed = [r for r in self._table(site).values() if r["status"] == "listed"]
        listed.sort(key=lambda r: (r.get("dates_checked_at") is not None, r.get("dates_checked_at") or ""))
        return [{k: r.get(k) for k in ("id", "name", "url", "image_url", "dates_checked_at")} for r in listed[:limit]]

    def get_performance_states(self, site, show_id):
        self._maybe_fail("get_performance_states")
        return {i: dict(r) for i, r in self._perfs(site).items() if r["show_id"] == show_id}

    def set_performances_missing(self, site, counts):
        self._maybe_fail("set_performances_missing")
        for perf_id, count in counts.items():
            self._perfs(site)[perf_id]["missing_checks"] = count

    def rearm_performances(self, site, ids, now):
        self._maybe_fail("rearm_performances")
        for perf_id in ids:
            self._perfs(site)[perf_id].update(alert_pending=True, missing_checks=0, first_seen_at=now)

    def insert_performances(self, site, rows):
        self._maybe_fail("insert_performances")
        for row in rows:
            self._perfs(site).setdefault(row["id"], dict(row, last_alerted_at=None))

    def set_dates_checked(self, site, show_id, checked_at):
        self._maybe_fail("set_dates_checked")
        if show_id in self._table(site):
            self._table(site)[show_id]["dates_checked_at"] = checked_at

    def get_pending_performances(self, site):
        self._maybe_fail("get_pending_performances")
        return [dict(r) for r in self._perfs(site).values() if r["alert_pending"]]

    def mark_performances_alerted(self, site, ids, alerted_at):
        self._maybe_fail("mark_performances_alerted")
        for perf_id in ids:
            self._perfs(site)[perf_id].update(alert_pending=False, last_alerted_at=alerted_at)

    def discard_pending_performances(self, site, ids):
        self._maybe_fail("discard_pending_performances")
        for perf_id in ids:
            self._perfs(site)[perf_id]["alert_pending"] = False

    # Blacklist lookup used by the alert sender
    def get_houseseats_user_blacklists_for_shows(self, show_ids):
        return {}

    def get_fillaseat_user_blacklists_for_shows(self, show_ids):
        return {}

    def row(self, site, show_id):
        return self._table(site)[show_id]


def shows(*ids):
    return {i: {"name": f"Show {i}", "url": f"https://x/{i}", "image_url": f"https://img/{i}.jpg"} for i in ids}
