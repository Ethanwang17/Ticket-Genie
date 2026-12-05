"""Helpers shared by both scrapers: request headers, cookie storage, the poll
interval, the guard that stops a bad scrape from wiping the stored show list,
deciding which shows to alert, login backoff and failure alerts."""

import json
import logging
import os
import random
import time

from requests.utils import cookiejar_from_dict, dict_from_cookiejar

logger = logging.getLogger(__name__)

# One fixed desktop browser identity for every request. A user agent that never
# changes looks like one person; rotating it inside a logged-in session does not.
# Set SCRAPER_USER_AGENT to the exact string your own browser sends (search
# "what is my user agent") and update it when your browser updates.
DEFAULT_USER_AGENT = (
	"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
	"(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36"
)
USER_AGENT = os.environ.get("SCRAPER_USER_AGENT") or DEFAULT_USER_AGENT

# Accept-Encoding is left to requests, which only advertises encodings it can
# decode. Sec-Fetch-* headers are left out: requests cannot send the full set a
# real browser sends, and a partial set is a mismatch of its own.
_BASE_HEADERS = {
	"User-Agent": USER_AGENT,
	"Accept-Language": "en-US,en;q=0.9",
}


def page_headers(referer=None):
	"""Headers for loading a normal page or submitting a form."""
	headers = dict(_BASE_HEADERS)
	headers["Accept"] = "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8"
	if referer:
		headers["Referer"] = referer
	return headers


def xhr_headers(referer=None):
	"""Headers for the background data requests a page makes with JavaScript."""
	headers = dict(_BASE_HEADERS)
	headers["Accept"] = "*/*"
	headers["X-Requested-With"] = "XMLHttpRequest"
	if referer:
		headers["Referer"] = referer
	return headers


def cookie_path(filename):
	"""Use the Docker volume when it exists, else the working directory."""
	if os.path.isdir("/app/data"):
		return os.path.join("/app/data", filename)
	return filename


def load_cookies(session, path):
	try:
		if os.path.exists(path):
			with open(path, "r") as f:
				session.cookies = cookiejar_from_dict(json.load(f))
			logger.info(f"Loaded cookies from {path}")
	except Exception as e:
		logger.warning(f"Failed to load cookies from {path}: {e}")


def save_cookies(session, path):
	try:
		with open(path, "w") as f:
			json.dump(dict_from_cookiejar(session.cookies), f)
		logger.info(f"Saved cookies to {path}")
	except Exception as e:
		logger.warning(f"Failed to save cookies to {path}: {e}")


class ShowCountGuard:
	"""Decides whether a scrape is trustworthy enough to replace the stored shows.

	A failed login or a changed page can return no shows, or only some of them,
	without raising an error. Storing that result and then storing the next good
	scrape would make every show look new and DM everyone about all of them.

	- An empty scrape is never stored while shows are stored.
	- A scrape with fewer than min_ratio of the stored count is held back until
	  it repeats for confirm_cycles cycles in a row, then accepted as real.
	"""

	def __init__(self, site, min_ratio=0.5, confirm_cycles=3):
		self.site = site
		self.min_ratio = min_ratio
		self.confirm_cycles = confirm_cycles
		self.suspicious_cycles = 0

	def check(self, scraped_count, stored_count):
		"""Return (accept, alert_message). alert_message is set only on the
		first rejected cycle of a run, so the channel is not spammed."""
		if stored_count == 0:
			self.suspicious_cycles = 0
			return scraped_count > 0, None

		if scraped_count == 0:
			reason = f"scrape returned 0 shows (stored: {stored_count})"
		elif scraped_count < stored_count * self.min_ratio:
			if self.suspicious_cycles + 1 >= self.confirm_cycles:
				logger.warning(
					f"{self.site}: show count dropped to {scraped_count} (from {stored_count}) "
					f"for {self.confirm_cycles} cycles in a row; accepting it as real"
				)
				self.suspicious_cycles = 0
				return True, None
			reason = f"show count dropped from {stored_count} to {scraped_count}"
		else:
			if self.suspicious_cycles:
				logger.info(f"{self.site}: show count back to normal ({scraped_count})")
			self.suspicious_cycles = 0
			return True, None

		self.suspicious_cycles += 1
		logger.warning(f"{self.site}: {reason}; not updating stored shows (cycle {self.suspicious_cycles})")
		if self.suspicious_cycles == 1:
			return False, (
				f"⚠️ {self.site}: {reason}. Stored shows were left unchanged and no alerts were sent. "
				"This usually means the login failed or the page changed."
			)
		return False, None


# Time between polls. A fresh random wait is picked after every cycle, so the
# requests don't land on a fixed beat.
POLL_MIN_SECONDS = 120
POLL_MAX_SECONDS = 180


def next_poll_seconds():
	return random.uniform(POLL_MIN_SECONDS, POLL_MAX_SECONDS)


class ReturningShowFilter:
	"""Decides which newly listed shows are worth an alert.

	A show that drops off the list and comes back within cooldown_seconds is
	treated as a blip (a page glitch or seats briefly held) and not alerted
	again. One that comes back after longer than that is alerted, since seats
	coming back after a while is worth knowing about.

	The record of removed shows lives in memory, so a restart forgets it and a
	show that returns soon after a restart is alerted as usual.
	"""

	def __init__(self, site, cooldown_seconds=6 * 3600):
		self.site = site
		self.cooldown_seconds = cooldown_seconds
		self.removed_at = {}

	def shows_to_alert(self, previous_ids, current_ids, now=None):
		now = time.time() if now is None else now
		previous_ids, current_ids = set(previous_ids), set(current_ids)

		for show_id in previous_ids - current_ids:
			self.removed_at[show_id] = now

		alert_ids = set()
		for show_id in current_ids - previous_ids:
			removed = self.removed_at.pop(show_id, None)
			if removed is not None and now - removed < self.cooldown_seconds:
				minutes = int((now - removed) // 60)
				logger.info(f"{self.site}: show {show_id} came back after {minutes} min; not alerting again")
			else:
				alert_ids.add(show_id)

		# Forget removals older than the cooldown; they would be alerted anyway
		self.removed_at = {
			show_id: removed for show_id, removed in self.removed_at.items()
			if now - removed < self.cooldown_seconds
		}
		return alert_ids


def pick_shows_to_alert(scraped_ids, current_ids, known_ids, returning_filter):
	"""Return the IDs from this scrape that deserve an alert.

	- Brand new: never seen before (not in the all-shows history). Always alerted.
	- Returning: seen before, missing from the current list, now back. Alerted
	  only if returning_filter says it was gone long enough.
	- If the current-shows table is empty (first run or a cleared table), shows
	  we have seen before are not re-announced, which would be a flood.
	"""
	scraped_ids, current_ids, known_ids = set(scraped_ids), set(current_ids), set(known_ids)
	brand_new = scraped_ids - known_ids - current_ids
	# Always run the filter so its record of removed shows stays up to date
	returning = returning_filter.shows_to_alert(current_ids, scraped_ids) & known_ids
	if not current_ids:
		if returning:
			logger.warning(
				f"{returning_filter.site}: current shows table was empty; not re-announcing "
				f"{len(returning)} shows already in the history"
			)
		returning = set()
	return brand_new | returning


class LoginBackoff:
	"""Spaces out login attempts after the site rejects our credentials, so a
	wrong or changed password doesn't mean ~250 failed logins a day (and a
	possible account lock). Waits double after each failure: 10 min, 20, 40, ...
	up to 6 hours. Network errors are not login failures and don't count."""

	def __init__(self, site, base_seconds=600, max_seconds=6 * 3600):
		self.site = site
		self.base_seconds = base_seconds
		self.max_seconds = max_seconds
		self.failures = 0
		self.next_attempt_at = 0.0
		self.last_success_at = None

	def can_try(self, now=None):
		now = time.time() if now is None else now
		return now >= self.next_attempt_at

	def failed(self, now=None):
		now = time.time() if now is None else now
		self.failures += 1
		wait = min(self.base_seconds * 2 ** (self.failures - 1), self.max_seconds)
		self.next_attempt_at = now + wait
		logger.warning(f"{self.site}: login failed ({self.failures} in a row); next attempt in {int(wait // 60)} min")

	def succeeded(self, now=None):
		now = time.time() if now is None else now
		self.failures = 0
		self.next_attempt_at = 0.0
		self.last_success_at = now

	def recently_logged_in(self, within_seconds=1800, now=None):
		"""True if we logged in successfully within the window. Used so an empty
		list right after a good login isn't treated as a dropped session again."""
		now = time.time() if now is None else now
		return self.last_success_at is not None and now - self.last_success_at < within_seconds

	def hold_message(self, now=None):
		now = time.time() if now is None else now
		minutes = max(1, int((self.next_attempt_at - now) // 60))
		return f"login on hold for {minutes} more min after {self.failures} rejected login(s); check the account password"


class FailureAlerts:
	"""Turns per-cycle failures into a few Discord messages instead of one per cycle.

	- Alert once when a bot has failed alert_after_failures cycles in a row, or
	  has been failing for alert_after_seconds, whichever comes first.
	- While it stays broken, remind every reminder_seconds.
	- Say once when it recovers, if an alert went out.
	Returns the message to send, or None.
	"""

	def __init__(self, site, alert_after_failures=3, alert_after_seconds=600, reminder_seconds=6 * 3600):
		self.site = site
		self.alert_after_failures = alert_after_failures
		self.alert_after_seconds = alert_after_seconds
		self.reminder_seconds = reminder_seconds
		self._reset()

	def _reset(self):
		self.consecutive_failures = 0
		self.failing_since = None
		self.last_alert_at = None

	def failure(self, error, now=None):
		now = time.time() if now is None else now
		self.consecutive_failures += 1
		if self.failing_since is None:
			self.failing_since = now
		failing_for = int((now - self.failing_since) // 60)

		if self.last_alert_at is None:
			if (self.consecutive_failures >= self.alert_after_failures
					or now - self.failing_since >= self.alert_after_seconds):
				self.last_alert_at = now
				return (f"⚠️ {self.site} is failing: {error} "
						f"({self.consecutive_failures} failed cycles over {failing_for} min). "
						"You'll get a reminder every few hours and a message when it recovers.")
		elif now - self.last_alert_at >= self.reminder_seconds:
			self.last_alert_at = now
			return (f"⚠️ {self.site} is still failing after {failing_for} min "
					f"({self.consecutive_failures} cycles). Latest error: {error}")
		return None

	def success(self, now=None):
		now = time.time() if now is None else now
		message = None
		if self.last_alert_at is not None:
			failing_for = int((now - self.failing_since) // 60)
			message = f"✅ {self.site} recovered after {failing_for} min ({self.consecutive_failures} failed cycles)."
		elif self.consecutive_failures:
			logger.info(f"{self.site}: recovered after {self.consecutive_failures} failed cycle(s)")
		self._reset()
		return message


def is_valid_show_id(show_id):
	"""Every ID either site has ever used is numeric; anything else means the
	page or data format changed and the row shouldn't be stored or alerted."""
	return isinstance(show_id, (str, int)) and str(show_id).isdigit()
