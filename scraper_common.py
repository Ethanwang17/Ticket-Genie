"""Helpers shared by both scrapers: request headers, cookie storage, the poll
interval, the show-count guard, ID validation, login backoff, failure alerts and
the heartbeat for monitoring."""

import json
import logging
import os
import random
import time

import requests
from requests.cookies import RequestsCookieJar, create_cookie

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
	"""Restore saved cookies with their domain, path, Secure flag and expiry.
	A file in the old format (a plain name -> value dict) has no scope, so it is
	ignored and the bot logs in again."""
	try:
		if not os.path.exists(path):
			return
		with open(path, "r") as f:
			saved = json.load(f)
		if not isinstance(saved, list):
			logger.info(f"Ignoring cookies in the old format at {path}; logging in again")
			return
		jar = RequestsCookieJar()
		now = time.time()
		for item in saved:
			if not item.get("domain"):
				continue
			if item.get("expires") is not None and item["expires"] < now:
				continue
			jar.set_cookie(create_cookie(
				name=item["name"], value=item["value"], domain=item["domain"],
				path=item.get("path") or "/", secure=bool(item.get("secure")),
				expires=item.get("expires"), rest={"HttpOnly": item.get("httponly")} if item.get("httponly") else {},
			))
		session.cookies = jar
		logger.info(f"Loaded cookies from {path}")
	except Exception as e:
		logger.warning(f"Failed to load cookies from {path}: {e}")


def save_cookies(session, path):
	"""Write the cookies with their attributes, atomically and readable only by
	the application user."""
	temp = f"{path}.tmp"
	try:
		saved = [
			{
				"name": c.name, "value": c.value, "domain": c.domain, "path": c.path,
				"secure": bool(c.secure), "expires": c.expires,
				"httponly": c.has_nonstandard_attr("HttpOnly"),
			}
			for c in session.cookies
		]
		fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
		with os.fdopen(fd, "w") as f:
			json.dump(saved, f)
		os.chmod(temp, 0o600)
		os.replace(temp, path)
		logger.info(f"Saved cookies to {path}")
	except Exception as e:
		logger.warning(f"Failed to save cookies to {path}: {e}")
		try:
			os.remove(temp)
		except OSError:
			pass


class ShowCountGuard:
	"""Decides whether a scrape is complete enough to trust its absences.

	A failed login or a changed page can return no shows, or only some of them,
	without raising an error. Treating the missing shows as gone would make them
	alert as "back" once the page is fixed.

	- An empty scrape's absences are never trusted while shows are listed.
	- A scrape with fewer than min_ratio of the listed count is held back until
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
				f"⚠️ {self.site}: {reason}. Shows missing from this scrape were not marked as gone. "
				"This usually means the login failed or the page changed."
			)
		return False, None


# Time between polls. A fresh random wait is picked after every cycle, so the
# requests don't land on a fixed beat.
POLL_MIN_SECONDS = 120
POLL_MAX_SECONDS = 180


def next_poll_seconds():
	return random.uniform(POLL_MIN_SECONDS, POLL_MAX_SECONDS)


def scrape_hours():
	"""The hours (Pacific time) the bots scrape in, as (start, end): from start
	up to but not including end. Set SCRAPE_START_HOUR and SCRAPE_END_HOUR to
	change them, e.g. 0 and 24 for all day. Defaults to 6 AM to 5 PM."""
	try:
		start = int(os.environ.get("SCRAPE_START_HOUR", 6))
		end = int(os.environ.get("SCRAPE_END_HOUR", 17))
	except ValueError:
		logger.error("SCRAPE_START_HOUR / SCRAPE_END_HOUR must be whole numbers; using 6 and 17")
		return 6, 17
	if not (0 <= start < end <= 24):
		logger.error(f"Scrape hours {start}-{end} are not valid (need 0 <= start < end <= 24); using 6 and 17")
		return 6, 17
	return start, end


def in_scrape_window(hour):
	start, end = scrape_hours()
	return start <= hour < end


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
		self.last_error = None

	@property
	def alerted(self):
		"""True while the bot is failing and an alert has gone out."""
		return self.last_alert_at is not None

	def failure(self, error, now=None):
		now = time.time() if now is None else now
		self.consecutive_failures += 1
		self.last_error = str(error)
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


class Heartbeat:
	"""Reports to an Uptime Kuma push monitor that a bot's loop is alive, after
	every loop iteration, if url_env names a set environment variable.

	It says "up" while the bot works, including outside scrape hours, and
	"down" only once FailureAlerts has decided the bot is failing, so Uptime
	Kuma notifies once per outage rather than on every failed cycle. If the
	process or the loop dies, the pings stop and Uptime Kuma notices that too.
	"""

	def __init__(self, site, url_env, timeout=5):
		self.site = site
		self.url_env = url_env
		self.timeout = timeout
		self._ping_failing = False

	def _push_url(self):
		"""The push URL without its query string (Kuma's copy button includes
		?status=up&msg=OK&ping=, which beat() sets itself)."""
		url = os.environ.get(self.url_env, "").strip()
		return url.split("?", 1)[0] if url else ""

	def beat(self, up=True, message="OK"):
		"""Blocking; call it from a worker thread. Never raises."""
		url = self._push_url()
		if not url:
			return
		try:
			response = requests.get(
				url,
				params={"status": "up" if up else "down", "msg": str(message)[:200], "ping": ""},
				timeout=self.timeout,
			)
			response.raise_for_status()
			if self._ping_failing:
				logger.info(f"{self.site}: Uptime Kuma pings working again")
			self._ping_failing = False
		except Exception as e:
			# Log once per run of failures; the monitor itself will notice
			if not self._ping_failing:
				logger.warning(f"{self.site}: Uptime Kuma ping failed: {e}")
			self._ping_failing = True
