import os
import time
import logging
import asyncio
import discord
from discord.ext import tasks
import requests
import re
import pytz
from datetime import datetime
import random
import html
from supabase_client import SupabaseDB
from scraper_common import (
	POLL_MIN_SECONDS, FailureAlerts, Heartbeat, LoginBackoff, cookie_path, in_scrape_window, is_valid_show_id, load_cookies,
	next_poll_seconds, scrape_hours, page_headers, save_cookies, xhr_headers,
)
from show_tracker import ShowTracker
from alerts import deliver_alerts, deliver_and_mark
from notifications import queue_enabled, enqueue_alerts
from performances import PerformanceTracker, parse_houseseats_performances, refresh_dates
from bot_common import BotKit, require_int_env

# environment variables
HOUSESEATS_EMAIL = os.environ.get('HOUSESEATS_EMAIL')
HOUSESEATS_PASSWORD = os.environ.get('HOUSESEATS_PASSWORD')
DISCORD_BOT_TOKEN = os.environ.get('HOUSESEATS_DISCORD_BOT_TOKEN')
DISCORD_CHANNEL_ID = require_int_env('HOUSESEATS_DISCORD_CHANNEL_ID')

# (connect timeout, read timeout) in seconds for all normal HTTP requests.
HTTP_TIMEOUT = (10, 30)

# Set enhanced logging configuration
logging.basicConfig(
	level=logging.INFO,
	format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
	datefmt='%Y-%m-%d %H:%M:%S'
)
logger = logging.getLogger(__name__)
logger.info("HouseSeats Bot initializing...")

# Initialize Discord bot with necessary intents and application commands
intents = discord.Intents.default()
intents.guilds = True
intents.members = not queue_enabled()
bot = discord.Bot(intents=intents)

# Add this constant with the other environment variables
PST_TIMEZONE = pytz.timezone('America/Los_Angeles')

# Initialize Supabase DB
logger.info("Connecting to Supabase database...")
db = SupabaseDB()
logger.info("Supabase database connection established")

tracker = ShowTracker(db, "houseseats", "HouseSeats")
performance_tracker = PerformanceTracker(db, "houseseats", "HouseSeats", track_returns=True)
kit = BotKit(
	bot, db, site="houseseats", label="House Seats", channel_id=DISCORD_CHANNEL_ID,
	pushover_token_env="HOUSESEATS_PUSHOVER_API_TOKEN", command_prefix="", blacklist=not queue_enabled(),
)
kit.register_commands(all_shows_command="houseseats_all_shows")
send_discord_message = kit.send_channel
send_pushover_notification = kit.send_pushover
make_blacklist_view = kit.blacklist_view

class HouseSeatsAuthError(Exception):
	pass

class HouseSeatsLoggedOut(HouseSeatsAuthError):
	"""The site sent its login form instead of the shows list."""

class HouseSeatsEmptyList(HouseSeatsAuthError):
	"""The shows list came back with no shows, which often means a dropped session."""

# Base URLs
HOUSESEATS_LOGIN_URL = 'https://lv.houseseats.com/member/index.bv'
HOUSESEATS_IMG_URL = 'https://lv.houseseats.com/resources/media/'
HOUSESEATS_SHOW_URL = 'https://lv.houseseats.com/member/tickets/view/'
HOUSESEATS_SHOWS_URL = 'https://lv.houseseats.com/member/ajax/upcoming-shows.bv?supersecret=&search=&sortField=&startMonthYear=&endMonthYear=&startDate=&endDate=&start={start}'
HOUSESEATS_MAX_PAGES = 10
HOUSESEATS_SHOW_PATTERN = r'<h1><a href="./tickets/view/\?showid=(\d+)">(.*?)</a></h1>'
HOUSESEATS_COOKIES_PATH = cookie_path("houseseats_cookies.json")

# One session for the life of the process, so the bot logs in only when the
# site has dropped the session instead of on every cycle.
session = None
login_backoff = LoginBackoff("HouseSeats")
failure_alerts = FailureAlerts("HouseSeats")
heartbeat = Heartbeat("houseseats", "HOUSESEATS_HEARTBEAT_URL")

# Whether the shows endpoint splits its list into pages (via start=). Unknown
# until a fetch asks for a second page. page_size is the first page's length at
# that check: when paged, later cycles only ask for more after a full first
# page; when not paged, the check runs again once the list grows past it, and
# at least every HOUSESEATS_REPROBE_SECONDS (a first page that is already full
# can hide a second page that appears later without the first page growing).
houseseats_paging = None
houseseats_page_size = None
houseseats_paging_checked_at = None  # time.monotonic() of the last decision
HOUSESEATS_REPROBE_SECONDS = 3600

def get_session():
	global session
	if session is None:
		session = requests.Session()
		load_cookies(session, HOUSESEATS_COOKIES_PATH)
	return session

def login(session):
	logger.info("Logging in to HouseSeats...")
	login_data = {
		'submit': 'login',
		'lastplace': '',
		'email': HOUSESEATS_EMAIL,
		'password': HOUSESEATS_PASSWORD
	}
	response = session.post(
		HOUSESEATS_LOGIN_URL,
		data=login_data,
		headers=page_headers(referer=HOUSESEATS_LOGIN_URL),
		timeout=HTTP_TIMEOUT,
	)
	if response.status_code != 200:
		raise Exception(f"Login failed with status code: {response.status_code}")

def fetch_page(session, start):
	"""Return the (show_id, name) pairs on one page of the upcoming shows list.

	Raises HouseSeatsLoggedOut when the reply is the login form."""
	response = session.get(
		HOUSESEATS_SHOWS_URL.format(start=start),
		headers=xhr_headers(referer=HOUSESEATS_LOGIN_URL),
		timeout=HTTP_TIMEOUT,
	)
	response.raise_for_status()
	text = response.text
	if 'type="password"' in text.lower() or 'name="password"' in text.lower():
		raise HouseSeatsLoggedOut("Shows request returned the login form")
	return re.findall(HOUSESEATS_SHOW_PATTERN, text)

def fetch_shows(session):
	"""Return the (show_id, name) pairs on every page of the upcoming shows list."""
	global houseseats_paging, houseseats_page_size, houseseats_paging_checked_at

	shows = fetch_page(session, 0)
	if not shows:
		raise HouseSeatsEmptyList("Shows request returned no shows")

	if houseseats_paging is False:
		stale = (houseseats_paging_checked_at is not None
			and time.monotonic() - houseseats_paging_checked_at >= HOUSESEATS_REPROBE_SECONDS)
		if len(shows) <= houseseats_page_size and not stale:
			return shows
		if len(shows) > houseseats_page_size:
			# The list has grown since we decided it isn't paged; check again
			logger.info(f"HouseSeats list grew to {len(shows)} shows; checking again whether it is paged")
		else:
			logger.info("HouseSeats list was last checked for pages a while ago; checking again whether it is paged")
		houseseats_paging = None
	elif houseseats_paging and len(shows) < houseseats_page_size:
		return shows  # the first page wasn't full, so there is no second page

	first_page_size = len(shows)
	seen_ids = {show_id for show_id, _ in shows}
	for _ in range(HOUSESEATS_MAX_PAGES - 1):
		time.sleep(random.uniform(1, 2))
		page = fetch_page(session, len(shows))
		new_rows = [row for row in page if row[0] not in seen_ids]

		if houseseats_paging is None:
			# Does start= give us more shows?
			houseseats_paging = bool(new_rows)
			houseseats_page_size = first_page_size
			houseseats_paging_checked_at = time.monotonic()
			if houseseats_paging:
				logger.info(f"HouseSeats shows list is paged ({first_page_size} per page); fetching every page")
			else:
				logger.info(f"HouseSeats shows list is not paged at {first_page_size} shows; fetching only the first page")

		if not new_rows:
			break
		shows.extend(new_rows)
		seen_ids.update(row[0] for row in new_rows)
		if len(page) < houseseats_page_size:
			break  # a short page is the last one
	else:
		logger.warning(f"HouseSeats: stopped after {HOUSESEATS_MAX_PAGES} pages; there may be more shows")

	return shows

def fetch_shows_logging_in_if_needed(session):
	"""Fetch the shows, logging in only when the site has dropped the session.

	Raises if a login is needed but on hold after rejected logins, or if the
	site still sends the login form right after we log in (wrong password)."""
	try:
		return fetch_shows(session)
	except HouseSeatsLoggedOut as e:
		reason = str(e)
	except HouseSeatsEmptyList as e:
		if login_backoff.recently_logged_in():
			# We logged in recently, so the session is fine; the list may really be
			# empty. Don't log in again every cycle; the show-count guard decides.
			return []
		reason = str(e)

	if not login_backoff.can_try():
		raise Exception(login_backoff.hold_message())

	logger.info(f"HouseSeats session not valid ({reason}), logging in")
	login(session)
	try:
		shows = fetch_shows(session)
	except HouseSeatsLoggedOut:
		login_backoff.failed()
		raise Exception("login was rejected (the site still shows the login form)")
	except HouseSeatsEmptyList:
		shows = []  # logged in but no shows: let the guard decide
	login_backoff.succeeded()
	save_cookies(session, HOUSESEATS_COOKIES_PATH)
	return shows

def fetch_show_performances(show_id):
	"""Blocking. The show's bookable dates from its page, or None if the site
	sent the login form (the main fetch handles logging in)."""
	time.sleep(random.uniform(1, 2))
	response = get_session().get(
		f"{HOUSESEATS_SHOW_URL}?showid={show_id}",
		headers=page_headers(referer=HOUSESEATS_LOGIN_URL),
		timeout=HTTP_TIMEOUT,
	)
	response.raise_for_status()
	if 'type="password"' in response.text.lower():
		return None
	return parse_houseseats_performances(response.text)

def scrape_houseseats():
	"""One scrape cycle. Blocking (HTTP and database calls), so it runs in a
	worker thread. Returns (pending_alerts, warning): the alerts still to be
	delivered, and the show-count guard's warning if the scrape looked
	incomplete. Raises on failure."""
	shows = fetch_shows_logging_in_if_needed(get_session())
	logger.info(f"Found {len(shows)} shows on HouseSeats page")

	scraped_shows_dict = {}
	for show_id, show_name in shows:
		show_name = html.unescape(show_name.strip())
		if not is_valid_show_id(show_id):
			logger.warning(f"Skipping HouseSeats row with unexpected ID {show_id!r}")
			continue
		if show_name and 'See All Dates' not in show_name:
			scraped_shows_dict[show_id] = {
				'name': show_name,
				'url': f"{HOUSESEATS_SHOW_URL}?showid={show_id}",
				'image_url': f"{HOUSESEATS_IMG_URL}{show_id}.jpg",
			}
	logger.info(f"Processed {len(scraped_shows_dict)} valid HouseSeats shows")

	warning = tracker.record_scrape(scraped_shows_dict)
	return tracker.pending_alerts(), warning

async def run_houseseats_cycle():
	"""Scrape, record, then deliver any pending alerts and mark them sent."""
	try:
		pending, warning = await asyncio.to_thread(scrape_houseseats)
	except Exception as e:
		logger.error(f"An error occurred in HouseSeats scraping: {e}", exc_info=True)
		message = failure_alerts.failure(e)
		if message:
			await send_discord_message(message_text=message)
		return

	if warning:
		# The show-count guard ignored this scrape's absences; it alerts on its own
		await send_discord_message(message_text=warning)

	# Best effort: dates for these alerts, and a couple of show pages for new dates
	date_alerts = await asyncio.to_thread(refresh_dates, performance_tracker, pending, fetch_show_performances)

	handed_off = True
	if not pending and not date_alerts:
		logger.info("No new shows found in this cycle")
	elif queue_enabled():
		# A failure here raises, so the loop counts it and the failure counter keeps growing
		await asyncio.to_thread(enqueue_alerts, db, tracker.site, pending, date_alerts)
	else:
		common = dict(failure_alerts=failure_alerts, send_message=send_discord_message)
		if pending:
			handed_off &= await deliver_and_mark("HouseSeats", pending, notify=notify_users_about_new_shows, mark=tracker.mark_alerted, **common)
		if date_alerts:
			def mark_dates(delivered):
				performance_tracker.mark_alerted(
					[pid for show_id in delivered for pid in date_alerts[show_id]["performance_ids"]])
			handed_off &= await deliver_and_mark("HouseSeats date", date_alerts, notify=notify_users_about_new_shows, mark=mark_dates, **common)

	# Only a cycle that got its alerts handed off counts as healthy
	if handed_off and not warning:
		recovered = failure_alerts.success()
		if recovered:
			await send_discord_message(message_text=recovered)

async def notify_users_about_new_shows(new_shows):
	"""Alert the channel, Pushover and users. Returns the IDs delivered."""
	return await deliver_alerts(
		bot, "House Seats", new_shows,
		send_channel=send_discord_message,
		send_pushover=send_pushover_notification,
		pushover_title=lambda info: {"back": "🔁 House Seats: relisted", "dates": "📅 House Seats: new dates"}.get(info.get("reason"), "🎟️ House Seats Alert"),
		blacklists_for=db.get_houseseats_user_blacklists_for_shows,
		make_view=make_blacklist_view,
	)

async def scraping_task_iteration():
	# Pick a fresh random wait before the next cycle
	scraping_task.change_interval(seconds=next_poll_seconds())

	# Get current time in PST
	current_time = datetime.now(PST_TIMEZONE)
	logger.info(f"HouseSeats task started at {current_time.strftime('%Y-%m-%d %H:%M:%S PST')}")
	
	if in_scrape_window(current_time.hour):
		logger.info("Within scrape hours %s-%s PT, proceeding with scraping" % scrape_hours())
		await run_houseseats_cycle()
	else:
		logger.info(f"Outside scrape hours (current: {current_time.hour}:00 PT), skipping scrape")
	
	logger.info("HouseSeats task cycle completed")

@tasks.loop(seconds=POLL_MIN_SECONDS)
async def scraping_task():
	try:
		await scraping_task_iteration()
	except Exception as e:
		# Never let an error stop the loop for good; the next iteration retries
		logger.error(f"Unexpected error in HouseSeats loop: {e}", exc_info=True)
		message = failure_alerts.failure(e)
		if message:
			await send_discord_message(message_text=message)
	finally:
		up = not failure_alerts.alerted
		message = "OK" if up else f"failing: {failure_alerts.last_error}"
		await asyncio.to_thread(heartbeat.beat, up, message)

@scraping_task.before_loop
async def before_scraping_task():
	logger.info("Waiting for HouseSeats bot to be ready...")
	await bot.wait_until_ready()
	logger.info("HouseSeats bot is ready, starting periodic scraping task...")

# Bot event handlers
@bot.event
async def on_ready():
	logger.info(f"HouseSeats Bot logged in as {bot.user} (ID: {bot.user.id})")
	logger.info(f"Bot is connected to {len(bot.guilds)} guild(s)")
	for guild in bot.guilds:
		logger.info(f"  - {guild.name} (ID: {guild.id}) - {guild.member_count} members")
	
	if not scraping_task.is_running():
		logger.info("Starting HouseSeats periodic scraping task...")
		scraping_task.start()

@bot.event
async def on_connect():
	logger.info("HouseSeats Bot connected to Discord")

@bot.event
async def on_disconnect():
	logger.info("HouseSeats Bot disconnected from Discord (it reconnects on its own)")

@bot.event
async def on_resumed():
	logger.info("HouseSeats Bot resumed connection to Discord")

# Start the task when the bot is ready
# logger.info("Starting HouseSeats periodic scraping task...")
# scraping_task.start()

# Run the bot
if __name__ == "__main__":
	logger.info("Starting HouseSeats Discord bot...")
	bot.run(DISCORD_BOT_TOKEN)
