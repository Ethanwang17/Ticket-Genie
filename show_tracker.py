"""Decides which shows are new, back or gone, using each site's all-shows
table as the permanent record (see migrations/001_show_tracking.sql).

The rules, in short:
- A show ID never seen before gets a "new" alert.
- A show is only marked gone after it is missing from GONE_AFTER_SCANS trusted
  scrapes in a row and at least GONE_AFTER_SECONDS have passed, so one bad
  scrape or a short blip never counts.
- A gone show that is listed again gets a "back" alert, unless it was alerted
  within BACK_REALERT_MIN_SECONDS (a show flapping on and off).
- Additions are always trusted. Absences are only trusted when the scrape
  looks complete (see ShowCountGuard); otherwise they are ignored this time.
- Alerts are stored as pending and cleared only after they are delivered, so a
  crash or a Discord outage means they go out later instead of never.
"""

import logging
from datetime import datetime, timedelta, timezone

from scraper_common import ShowCountGuard

logger = logging.getLogger(__name__)

GONE_AFTER_SCANS = 3
GONE_AFTER_SECONDS = 15 * 60
BACK_REALERT_MIN_SECONDS = 60 * 60


def _parse(timestamp):
	if timestamp is None or isinstance(timestamp, datetime):
		return timestamp
	return datetime.fromisoformat(timestamp.replace("Z", "+00:00"))


def _iso(moment):
	return moment.isoformat() if isinstance(moment, datetime) else moment


def _row(show_id, info, **state):
	"""A full row for save_shows. Every row carries the same keys, which a
	single bulk upsert needs."""
	row = {"id": show_id, "name": info["name"], "url": info["url"], "image_url": info["image_url"]}
	row.update({key: _iso(value) for key, value in state.items()})
	return row


class ShowTracker:
	def __init__(self, db, site, label):
		"""db: SupabaseDB. site: table prefix ('houseseats'). label: for messages."""
		self.db = db
		self.site = site
		self.label = label
		self.guard = ShowCountGuard(label)

	def record_scrape(self, scraped, now=None):
		"""Store one validated scrape ({id: {name, url, image_url}}).

		Returns the guard's warning if the scrape looked incomplete (its
		absences were ignored), else None. Raises on any database error."""
		now = now or datetime.now(timezone.utc)
		listed = self.db.get_listed_shows(self.site)
		known = self.db.get_shows(self.site, scraped.keys())
		trust_absences, warning = self.guard.check(len(scraped), len(listed))

		rows = []
		for show_id, info in scraped.items():
			stored = known.get(show_id)
			pending = bool(stored and stored["alert_pending"])
			last_alerted = _parse(stored["last_alerted_at"]) if stored else None

			if stored is None:
				logger.info(f"{self.label}: new show {show_id} ({info['name']})")
				pending = True
			elif stored["last_seen_at"] is None and stored["last_alerted_at"] is None:
				# Added by the old code after the migration ran (the migration gives
				# every older row a last_alerted_at). The old code already alerted it.
				logger.info(f"{self.label}: show {show_id} was added before the switch; not alerting again")
				last_alerted = now
			elif stored["status"] == "gone":
				if last_alerted is None or now - last_alerted >= timedelta(seconds=BACK_REALERT_MIN_SECONDS):
					logger.info(f"{self.label}: show {show_id} ({info['name']}) is back")
					pending = True
				else:
					logger.info(f"{self.label}: show {show_id} is back but was alerted recently; not alerting again")

			rows.append(_row(
				show_id, info, status="listed", last_seen_at=now, missing_scans=0,
				missing_since=None, alert_pending=pending, last_alerted_at=last_alerted,
			))

		if trust_absences:
			for show_id, stored in listed.items():
				if show_id in scraped:
					continue
				missing_scans = stored["missing_scans"] + 1
				missing_since = _parse(stored["missing_since"]) or now
				gone = (missing_scans >= GONE_AFTER_SCANS
						and now - missing_since >= timedelta(seconds=GONE_AFTER_SECONDS))
				if gone:
					logger.info(f"{self.label}: show {show_id} ({stored['name']}) is gone")
				rows.append(_row(
					show_id, stored, status="gone" if gone else "listed",
					last_seen_at=_parse(stored["last_seen_at"]), missing_scans=missing_scans,
					missing_since=missing_since, alert_pending=stored["alert_pending"],
					last_alerted_at=_parse(stored["last_alerted_at"]),
				))

		self.db.save_shows(self.site, rows)
		return warning

	def pending_alerts(self):
		"""Alerts not yet delivered: {id: {name, url, image_url, reason}} where
		reason is 'new' (never alerted before) or 'back'."""
		return {
			row["id"]: {
				"name": row["name"], "url": row["url"], "image_url": row["image_url"],
				"reason": row.get("notification_reason") or ("new" if row["last_alerted_at"] is None else "back"),
				**({"occurrence_id": row["notification_occurrence_id"]} if "notification_occurrence_id" in row else {}),
			}
			for row in self.db.get_pending_alerts(self.site)
		}

	def mark_alerted(self, show_ids, now=None):
		now = now or datetime.now(timezone.utc)
		self.db.mark_alerted(self.site, show_ids, _iso(now))
