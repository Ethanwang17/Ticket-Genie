"""Performance dates: parsing them from show pages, and alerting when a show
that is already listed adds new dates.

Both sites list a show's performances on its own page, each with its own ID
(House Seats showEventid, FillASeat pid), but not on the list the bots poll.
So the bots check a couple of show pages per cycle, oldest-checked first, and
a full pass takes about an hour (see migrations/002_performances.sql).

- A show's first check records its dates silently (a baseline), so turning
  this on, or a restart, never announces dates that were already there.
- After that, a performance ID not seen before is a new date and is alerted,
  grouped per show.
- When a show itself is alerted as new or back, its page is fetched once and
  its dates go into that alert; they are recorded silently.
- House Seats only shows a ticket menu (and so an ID) for bookable
  performances, so a sold-out date disappears from the page. IDs are never
  forgotten, so a returning date is not "new" by itself. Instead, when a
  listed performance in the future is missing from RETURN_AFTER_MISSES checks
  in a row and then reappears, it is alerted again (House Seats only; it is
  unknown how FillASeat shows sold-out dates). Empty pages never count as
  missing, and a returned date is not alerted again within RETURN_COOLDOWN.
"""

import logging
import re
from collections import namedtuple
from datetime import date, datetime, timedelta, timezone

import pytz

logger = logging.getLogger(__name__)

# Show times on both sites are Las Vegas local time, stored without a zone
PACIFIC = pytz.timezone("America/Los_Angeles")


def pacific_now():
	return datetime.now(PACIFIC).replace(tzinfo=None)

Performance = namedtuple("Performance", "id starts_at label")

DATES_PER_ALERT = 6
RETURN_AFTER_MISSES = 3
RETURN_COOLDOWN = timedelta(hours=6)
# The notification queue expires a date alert six hours after its oldest
# pending date was first seen (see enqueue_notification). Pending dates older
# than this (an hour of margin) are dropped so they cannot shorten or expire
# the window of a fresh date batched with them.
PENDING_MAX_AGE = timedelta(hours=5)
# A show whose page can't be read is left alone for a while so it doesn't
# keep taking the rotation's slots: 5 minutes, doubling to at most an hour.
RETRY_BACKOFF_MIN = timedelta(minutes=5)
RETRY_BACKOFF_MAX = timedelta(hours=1)
# An empty first page is not trusted as a baseline (the page may be broken), but a show
# whose page is empty this many checks in a row has really no bookable dates yet, so it
# is baselined as empty and a date that opens later is alerted.
EMPTY_FIRST_BASELINE = 3


def _label(moment):
	"""'Thu Dec 10, 7:00 PM'"""
	hour = moment.strftime("%I").lstrip("0")
	return f"{moment:%a %b} {moment.day}, {hour}:{moment:%M %p}"


# --- House Seats ---

_HS_PANEL = re.compile(
	r'<div class="panel-heading">\s*(\w+)\s*</div>\s*'
	r'<div class="panel-body"><h4>([^<]*)</h4></div>\s*'
	r'<div class="panel-footer">([^<]*)</div>'
)


def _houseseats_datetime(day_text, time_text, today):
	"""'Dec 10th' + '7:00pm PST' -> datetime. The page leaves out the year: use
	this year, or next year if that would put it well in the past (a January
	date seen in December)."""
	match = re.match(r"([A-Za-z]{3})\w*\s+(\d{1,2})", day_text.strip())
	clock = re.match(r"(\d{1,2}:\d{2}\s*[ap]m)", time_text.strip(), re.I)
	if not match or not clock:
		return None
	month_day = datetime.strptime(f"{match.group(1)} {match.group(2)}", "%b %d")
	when = datetime.strptime(clock.group(1).replace(" ", "").lower(), "%I:%M%p")
	year = today.year
	if date(year, month_day.month, month_day.day) < date.fromordinal(today.toordinal() - 60):
		year += 1
	return datetime(year, month_day.month, month_day.day, when.hour, when.minute)


def parse_houseseats_performances(page, today=None):
	"""Performances on a House Seats show page. Only dates with a ticket menu
	(so with a showEventid) are returned."""
	today = today or pacific_now().date()
	panels = list(_HS_PANEL.finditer(page))
	performances = []
	for i, panel in enumerate(panels):
		end = panels[i + 1].start() if i + 1 < len(panels) else len(page)
		event = re.search(r"showEventid=(\d+)", page[panel.end():end])
		if not event:
			continue
		weekday, day_text, time_text = panel.groups()
		starts_at = _houseseats_datetime(day_text, time_text, today)
		label = _label(starts_at) if starts_at else f"{weekday} {day_text.strip()}, {time_text.strip()}"
		performances.append(Performance(event.group(1), starts_at, label))
	return performances


# --- FillASeat ---

_FS_PERFORMANCE = re.compile(
	r'event_info\.php\?pid=(\d+)".*?<div class="time-note">([^<]*)</div>', re.S
)


def parse_fillaseat_performances(page):
	"""Performances on a FillASeat event page ('Thursday December 10, 2026 @ 07:00 PM')."""
	performances = []
	for pid, text in _FS_PERFORMANCE.findall(page):
		try:
			starts_at = datetime.strptime(text.strip(), "%A %B %d, %Y @ %I:%M %p")
			label = _label(starts_at)
		except ValueError:
			starts_at, label = None, text.strip()
		performances.append(Performance(pid, starts_at, label))
	return performances


def date_labels(performances, limit=DATES_PER_ALERT, now=None):
	"""Labels of upcoming performances in date order, with '+N more' if long."""
	now = now or pacific_now()
	upcoming = sorted(
		(p for p in performances if p.starts_at is None or p.starts_at >= now),
		key=lambda p: (p.starts_at is None, p.starts_at or datetime.max),
	)
	labels = [p.label for p in upcoming[:limit]]
	if len(upcoming) > limit:
		labels.append(f"+{len(upcoming) - limit} more")
	return labels


def _expired(first_seen_at):
	"""True when a pending date has waited past PENDING_MAX_AGE (pending_alerts drops it)."""
	first_seen = _parse_time(first_seen_at)
	if first_seen is None:
		return False
	if first_seen.tzinfo is None:
		first_seen = first_seen.replace(tzinfo=timezone.utc)
	return datetime.now(timezone.utc) - first_seen >= PENDING_MAX_AGE


def _parse_time(value):
	"""A stored timestamp as a datetime (aware when it has a zone), or None."""
	if value is None or isinstance(value, datetime):
		return value
	return datetime.fromisoformat(value.replace("Z", "+00:00"))


class PerformanceTracker:
	"""Records performances per show and finds new dates to alert. All
	database calls raise on error; callers treat date checks as best effort."""

	def __init__(self, db, site, label, shows_per_cycle=2, track_returns=False):
		self.db = db
		self.site = site
		self.label = label
		self.shows_per_cycle = shows_per_cycle
		self.track_returns = track_returns
		# show_id -> (not_before, backoff): kept in memory, so a restart retries everything
		self._retry = {}
		self._empty_first = {}  # show_id -> consecutive empty first checks

	def note_failure(self, show_id, now=None):
		"""A show's page couldn't be read: leave it out of the rotation for a while."""
		now = now or datetime.now(timezone.utc)
		previous = self._retry.get(show_id)
		backoff = min(previous[1] * 2, RETRY_BACKOFF_MAX) if previous else RETRY_BACKOFF_MIN
		self._retry[show_id] = (now + backoff, backoff)

	def note_success(self, show_id):
		self._retry.pop(show_id, None)

	def shows_due(self, exclude=(), now=None):
		"""Listed shows whose dates were checked longest ago (never-checked first),
		skipping shows still backing off after a failed page."""
		now = now or datetime.now(timezone.utc)
		exclude = set(exclude)
		backing_off = {show_id for show_id, (not_before, _) in self._retry.items() if not_before > now}
		rows = self.db.get_shows_due_for_date_check(
			self.site, self.shows_per_cycle + len(exclude) + len(backing_off))
		return [row for row in rows if row["id"] not in exclude and row["id"] not in backing_off][:self.shows_per_cycle]

	def record(self, show_id, performances, alert_new, now=None):
		"""Store a show's performances. New ones are marked for an alert only if
		alert_new (the show had been checked before). Returns the new ones."""
		now = now or datetime.now(timezone.utc)
		states = self.db.get_performance_states(self.site, show_id)
		new = [p for p in performances if p.id not in states]
		if new:
			self.db.insert_performances(self.site, [
				{
					"id": p.id, "show_id": show_id,
					"starts_at": p.starts_at.isoformat() if p.starts_at else None,
					"label": p.label, "alert_pending": bool(alert_new),
				}
				for p in new
			])
			if alert_new:
				logger.info(f"{self.label}: show {show_id} has {len(new)} new date(s)")
		if self.track_returns and performances:
			self._track_returns(show_id, states, {p.id for p in performances}, now, count_misses=alert_new)
		self.db.set_dates_checked(self.site, show_id, now.isoformat())
		return new

	def _track_returns(self, show_id, states, present, now, count_misses=True):
		"""Count checks that missed an upcoming date, and re-alert one that comes
		back after enough misses. Only called for a non-empty page, so a broken
		or logged-out page is never read as a sell-out. With count_misses False
		(a first check, or the page fetch of a New or Back alert, which already
		announces what is on it) dates that are present only get their counter
		reset: nothing is counted or re-armed."""
		today = pacific_now()
		counts, rearm = {}, []
		for perf_id, row in states.items():
			starts_at = _parse_time(row.get("starts_at"))
			if starts_at is None or starts_at.replace(tzinfo=None) < today:
				continue
			misses = row.get("missing_checks") or 0
			if perf_id not in present:
				if count_misses and misses < RETURN_AFTER_MISSES:
					counts[perf_id] = misses + 1
				continue
			if misses == 0:
				continue
			if not count_misses:
				counts[perf_id] = 0
				continue
			last_alerted = _parse_time(row.get("last_alerted_at"))
			if last_alerted is not None and last_alerted.tzinfo is None:
				last_alerted = last_alerted.replace(tzinfo=timezone.utc)
			recently = last_alerted is not None and now - last_alerted < RETURN_COOLDOWN
			pending = bool(row.get("alert_pending")) and not _expired(row.get("first_seen_at"))
			if misses >= RETURN_AFTER_MISSES and not pending and not recently:
				rearm.append(perf_id)
			else:
				counts[perf_id] = 0
		if counts:
			self.db.set_performances_missing(self.site, counts)
		if rearm:
			self.db.rearm_performances(self.site, rearm, now.isoformat())
			logger.info(f"{self.label}: show {show_id} has {len(rearm)} date(s) back on sale")

	def pending_alerts(self, now=None):
		"""New-date alerts not yet delivered, grouped per show:
		{show_id: {name, url, image_url, reason: 'dates', dates, performance_ids}}.
		Dates already in the past are dropped (and returned for marking)."""
		now = now or pacific_now()
		rows = self.db.get_pending_performances(self.site)
		if not rows:
			return {}, []
		shows = self.db.get_shows(self.site, {row["show_id"] for row in rows})
		grouped, stale = {}, []
		for row in rows:
			if _expired(row.get("first_seen_at")):
				stale.append(row["id"])
				continue
			starts_at = datetime.fromisoformat(row["starts_at"]) if row.get("starts_at") else None
			if starts_at and starts_at.replace(tzinfo=None) < now:
				stale.append(row["id"])
				continue
			show = shows.get(row["show_id"])
			if show is None:
				stale.append(row["id"])
				continue
			entry = grouped.setdefault(row["show_id"], {
				"name": show["name"], "url": show["url"], "image_url": show["image_url"],
				"reason": "dates", "_performances": [], "performance_ids": [],
			})
			entry["_performances"].append(Performance(row["id"], starts_at and starts_at.replace(tzinfo=None), row["label"]))
			entry["performance_ids"].append(row["id"])
		for entry in grouped.values():
			entry["dates"] = date_labels(entry.pop("_performances"), now=now)
		return grouped, stale

	def discard_pending(self, performance_ids):
		"""Drop pending dates that were never delivered. Unlike mark_alerted this
		leaves last_alerted_at alone, so no return cooldown starts."""
		self.db.discard_pending_performances(self.site, list(performance_ids))

	def mark_alerted(self, performance_ids, now=None):
		now = now or datetime.now(timezone.utc)
		self.db.mark_performances_alerted(self.site, list(performance_ids), now.isoformat())


EMPTY_PAGES_WARNING = 10


def refresh_dates(tracker, pending, fetch_performances, max_alert_fetches=10):
	"""Best-effort date work for one cycle; never raises. Blocking, so run it
	in a worker thread.

	- Fetch the page of each show about to be alerted (if there aren't too
	  many) and put its dates into that alert, recording them silently.
	- Check the dates of the next shows in the rotation; new ones become
	  pending date alerts (except on a show's first check).

	fetch_performances(show_id) returns a list of Performance, or None when the
	page couldn't be read as a member page (then the show is skipped).
	Returns the pending date alerts, as PerformanceTracker.pending_alerts does.
	"""
	def check(show_id, alert_new):
		try:
			performances = fetch_performances(show_id)
		except Exception:
			tracker.note_failure(show_id)
			raise
		if performances is None:
			tracker.note_failure(show_id)
			return None
		if performances:
			tracker.empty_pages = 0
		else:
			tracker.empty_pages = getattr(tracker, "empty_pages", 0) + 1
			if tracker.empty_pages == EMPTY_PAGES_WARNING:
				logger.warning(
					f"{tracker.label}: the last {EMPTY_PAGES_WARNING} show pages had no dates; "
					"the page layout may have changed"
				)
		if not performances and not alert_new and not tracker.db.get_performance_states(tracker.site, show_id):
			# An empty page can't baseline a show that has no dates on record yet: a later
			# real page would announce every existing date. Back off, and only accept the
			# empty baseline after EMPTY_FIRST_BASELINE empty checks in a row.
			count = tracker._empty_first.get(show_id, 0) + 1
			if count < EMPTY_FIRST_BASELINE:
				tracker._empty_first[show_id] = count
				tracker.note_failure(show_id)
				return performances
		tracker._empty_first.pop(show_id, None)
		tracker.record(show_id, performances, alert_new=alert_new)
		tracker.note_success(show_id)
		return performances

	if pending and len(pending) <= max_alert_fetches:
		for show_id, info in pending.items():
			try:
				performances = check(show_id, alert_new=False)
				if performances:
					info["dates"] = date_labels(performances)
			except Exception as e:
				logger.warning(f"{tracker.label}: could not get dates for show {show_id}: {e}")

	try:
		due = tracker.shows_due(exclude=pending or ())
	except Exception as e:
		logger.warning(f"{tracker.label}: could not pick shows for a date check: {e}")
		due = []
	for show in due:
		try:
			check(show["id"], alert_new=show.get("dates_checked_at") is not None)
		except Exception as e:
			logger.warning(f"{tracker.label}: date check failed for show {show['id']}: {e}")

	try:
		alerts, stale = tracker.pending_alerts()
		if stale:
			tracker.discard_pending(stale)
		return alerts
	except Exception as e:
		logger.warning(f"{tracker.label}: could not read pending date alerts: {e}")
		return {}
