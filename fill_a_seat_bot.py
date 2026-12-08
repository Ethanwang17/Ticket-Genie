import requests
import re
import time
import json
import os
import discord
from discord.ext import tasks
import random
from datetime import datetime
import pytz
from discord.ui import Button, View
import logging
import asyncio
from supabase_client import SupabaseDB
from scraper_common import (
	POLL_MIN_SECONDS, FailureAlerts, Heartbeat, LoginBackoff, cookie_path, in_scrape_window, is_valid_show_id, load_cookies,
	next_poll_seconds, scrape_hours, page_headers, save_cookies, xhr_headers,
)
from show_tracker import ShowTracker
from alerts import deliver_alerts

logging.basicConfig(
	level=logging.INFO,
	format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
	datefmt='%Y-%m-%d %H:%M:%S'
)
logger = logging.getLogger(__name__)
logger.info("FillASeat Bot initializing...")

# Replace credentials import with environment variables
USERNAME = os.environ.get('FILLASEAT_USERNAME')
PASSWORD = os.environ.get('FILLASEAT_PASSWORD')
DISCORD_BOT_TOKEN = os.environ.get('FILLASEAT_DISCORD_BOT_TOKEN')
DISCORD_CHANNEL_ID = int(os.environ.get('FILLASEAT_DISCORD_CHANNEL_ID'))
PST_TIMEZONE = pytz.timezone('America/Los_Angeles')

# (connect timeout, read timeout) in seconds for all normal HTTP requests.
HTTP_TIMEOUT = (10, 30)

# Verify credentials are set (log at module initialization)
if not USERNAME or not PASSWORD:
	import logging
	logging.error("FILLASEAT_USERNAME or FILLASEAT_PASSWORD environment variables are not set!")

# URLs
LOGIN_PAGE_URL = 'https://www.fillaseatlasvegas.com/login2.php'
LOGIN_ACTION_URL = 'https://www.fillaseatlasvegas.com/login.php'  # Action URL from the form
EVENTS_URL_TEMPLATE = 'https://www.fillaseatlasvegas.com/account/event_json.php?callback=getEventsSelect_cb&_={timestamp}'

# Cookie persistence - use the volume path if it exists (Docker), else local file
COOKIES_PATH = cookie_path("fillaseat_cookies.json")
ACCOUNT_URL = "https://www.fillaseatlasvegas.com/account/index.php"

class FillASeatAuthError(Exception):
	pass

# Create a session to persist cookies
session = requests.Session()

def load_session_cookies(session, path=COOKIES_PATH):
	load_cookies(session, path)

def save_session_cookies(session, path=COOKIES_PATH):
	save_cookies(session, path)

# Load cookies if they exist
load_session_cookies(session)

login_backoff = LoginBackoff("FillASeat")
failure_alerts = FailureAlerts("FillASeat")
heartbeat = Heartbeat("fillaseat", "FILLASEAT_HEARTBEAT_URL")

# One fixed set of page headers for the life of the process
headers = page_headers(referer=LOGIN_PAGE_URL)

# Add Pushover notification function
def send_pushover_notification(message, title=None, url=None, image_url=None):
    user_key = os.environ.get('PUSHOVER_USER_KEY')
    api_token = os.environ.get('FILLASEAT_PUSHOVER_API_TOKEN')
    
    if not user_key or not api_token:
        # Silently return if keys aren't set to avoid log spam
        return False

    data = {
        "token": api_token,
        "user": user_key,
        "message": message
    }
    
    if title:
        data["title"] = title
    if url:
        data["url"] = url
        
    files = {}
    if image_url:
        try:
            # We must download the image bytes because Pushover requires the file itself,
            # it cannot fetch from a URL on its own.
            img_response = requests.get(image_url, timeout=5)
            if img_response.status_code == 200:
                # ("filename", file_bytes, "mime_type")
                files["attachment"] = ("show_image.jpg", img_response.content, "image/jpeg")
        except Exception as e:
            logger.error(f"Failed to download image for Pushover: {e}")

    try:
        # If files is provided, requests sends a multipart/form-data request
        response = requests.post(
            "https://api.pushover.net/1/messages.json",
            data=data,
            files=files if files else None,
            timeout=HTTP_TIMEOUT,
        )
        response.raise_for_status()
        logger.info(f"Pushover notification sent: {title}")
        return True
    except Exception as e:
        logger.error(f"Failed to send Pushover notification: {e}")
        return False

# Initialize Discord bot
intents = discord.Intents.default()
intents.guilds = True
intents.members = True
bot = discord.Bot(intents=intents)

# Initialize Supabase DB
logger.info("Connecting to Supabase database...")
db = SupabaseDB()
tracker = ShowTracker(db, "fillaseat", "FillASeat")
logger.info("Supabase database connection established")

def get_sessid(session, headers):
	"""
	Fetch the login page and extract the sessid value.
	"""
	response = session.get(LOGIN_PAGE_URL, headers=headers, timeout=HTTP_TIMEOUT)
	if response.status_code != 200:
		raise Exception(f"Failed to retrieve login page. Status code: {response.status_code}")
	
	# Use regex to extract the sessid value
	match = re.search(r'name=["\']sessid["\']\s+value=["\']([^"\']+)["\']', response.text)
	if not match:
		raise Exception("Failed to find sessid in the login form.")
	
	sessid = match.group(1)
	return sessid

def login(session, headers, sessid, username, password):
	"""
	Submit the login form with the provided credentials and sessid.
	"""
	payload = {
		'sessid': sessid,
		'username': username,
		'password': password,
		'submit': 'Login'
	}
	
	response = session.post(LOGIN_ACTION_URL, data=payload, headers=headers, timeout=HTTP_TIMEOUT)
	if response.status_code != 200:
		logger.error(f"FillASeat login request failed. Status code: {response.status_code}")
		raise Exception(f"Login request failed. Status code: {response.status_code}")
	
	return response

def is_login_successful(response):
	"""
	Determine if login was successful by checking for indicators in the response.
	"""
	# Check for error parameter in URL (FillASeat redirects to login2.php?error1=1 on failure)
	if "error1=1" in response.url or "error" in response.url.lower():
		logger.error("FillASeat login failed - invalid username/password")
		return False
	
	# Check for various success indicators
	response_lower = response.text.lower()
	
	if "logout.php" in response_lower:
		logger.info("FillASeat login successful")
		return True
	
	# Check for error messages that indicate failed login
	if "invalid username or password" in response_lower:
		logger.error("FillASeat login failed - invalid credentials")
		return False
	
	if "login" in response_lower and "password" in response_lower:
		logger.warning("FillASeat login failed - still seeing login form")
		return False
	
	# If we can't find logout link but also no clear error, check if we got redirected to account page
	if "account" in response.url.lower() or "/account/" in response.url:
		logger.info("FillASeat login successful")
		return True
	
	logger.warning("FillASeat login status unclear")
	return False

def fetch_events(session, headers):
	"""
	Fetch and parse events from the event_json.php endpoint.
	"""
	timestamp = int(time.time() * 1000)
	events_url = EVENTS_URL_TEMPLATE.format(timestamp=timestamp)
	
	# The events list is loaded by the account page's JavaScript, so send the
	# headers a script request from that page would carry.
	events_headers = xhr_headers(referer=ACCOUNT_URL)
	events_headers.pop("X-Requested-With")  # JSONP loads through a <script> tag, which doesn't send it
	response = session.get(events_url, headers=events_headers, timeout=HTTP_TIMEOUT)
	
	# Check for auth errors
	if response.status_code in (401, 403):
		raise FillASeatAuthError(f"Authentication failed with status code: {response.status_code}")
	
	if response.status_code != 200:
		raise Exception(f"Failed to retrieve events. Status code: {response.status_code}")
	
	# Check if response looks like a login page instead of JSONP
	if "login.php" in response.text or 'type="password"' in response.text.lower():
		raise FillASeatAuthError("Response looks like a login page.")
	
	match = re.search(r'getEventsSelect_cb\((.*)\)', response.text, re.DOTALL)
	if not match:
		logger.error("Response does not match expected JSONP format.")
		logger.error("----- Response Start -----")
		logger.error(response.text)
		logger.error("----- Response End -----")
		# If we can't parse JSONP but it wasn't a clear login page, 
		# it might still be an auth issue or just a changed format.
		# For now, we'll treat it as a generic exception unless it's clearly auth.
		raise Exception("Failed to parse JSONP response.")
	
	json_data = match.group(1)
	
	try:
		events = json.loads(json_data)
	except json.JSONDecodeError as e:
		raise Exception(f"JSON decoding failed: {e}")
	
	logger.info(f"Successfully fetched {len(events)} FillASeat events")
	
	return events

async def send_discord_message(message_text=None, embeds=None):
	"""Post to the bot's channel. Returns True if it was sent."""
	try:
		channel = await bot.fetch_channel(DISCORD_CHANNEL_ID)
		if channel is None:
			logger.error(f"Channel with ID {DISCORD_CHANNEL_ID} not found.")
			return False
		if embeds:
			await channel.send(content=message_text, embeds=embeds)
		else:
			await channel.send(content=message_text)
		logger.info("Discord message sent successfully!")
		return True
	except Exception as e:
		logger.error(f"Failed to send Discord message. Error: {e}")
		return False

class BlacklistButton(Button):
	def __init__(self, show_id: str, show_name: str, user_id: int):
		super().__init__(label="Blacklist", style=discord.ButtonStyle.secondary)
		self.show_id = show_id
		self.show_name = show_name
		self.user_id = user_id

	async def callback(self, interaction: discord.Interaction):
		try:
			# Defer the response immediately to prevent timeout
			await interaction.response.defer()
			
			# Check if the user is blacklisting their own message
			if interaction.user.id != self.user_id:
				await interaction.followup.send("You can only blacklist shows for yourself.", ephemeral=True)
				return
			
			try:
				db.add_fillaseat_user_blacklist(interaction.user.id, self.show_id)
				await interaction.followup.send(
					f"**`{self.show_name}`** has been added to your FillASeat blacklist.",
					ephemeral=True
				)
			except Exception as e:
				logger.error(f"Error adding show to FillASeat blacklist: {e}")
				await interaction.followup.send(
					"An error occurred while adding to the blacklist.",
					ephemeral=True
				)
		except Exception as e:
			logger.error(f"Error in BlacklistButton callback: {e}")

def make_blacklist_view(show_id, show_name, user_id):
	view = View(timeout=3600)
	view.add_item(BlacklistButton(show_id, show_name, user_id))
	return view

def image_is_available(url):
	"""FillASeat images can appear a little after the event; skip missing ones."""
	return session.head(url, timeout=5).status_code == 200

async def notify_users_about_new_shows(new_shows):
	"""Alert the channel, Pushover and users. Returns the IDs delivered."""
	return await deliver_alerts(
		bot, "FillASeat", new_shows,
		send_channel=send_discord_message,
		send_pushover=send_pushover_notification,
		pushover_title=lambda info: "🔁 Fill A Seat: show is back" if info.get("reason") == "back" else "🎟️ Fill A Seat Alert",
		blacklists_for=db.get_fillaseat_user_blacklists_for_shows,
		make_view=make_blacklist_view,
		image_ok=image_is_available,
	)

def fetch_events_logging_in_if_needed():
	"""Fetch the events, logging in only when the site has dropped the session.

	Raises if a login is needed but on hold after rejected logins, or if the
	site rejects the login."""
	try:
		# Occasionally visit the dashboard to look human
		if random.random() < 0.1:  # 10% chance
			try:
				logger.info("Performing random dashboard visit to mimic human behavior...")
				session.get(ACCOUNT_URL, headers=headers, timeout=HTTP_TIMEOUT)
				time.sleep(random.uniform(1, 3))  # Pause like a human reading
			except Exception as e:
				logger.warning(f"Random dashboard visit failed: {e}")

		events = fetch_events(session, headers)
		if events:
			return events
		if login_backoff.recently_logged_in():
			# We logged in recently, so the session is fine and the list may really
			# be empty. Don't log in again every cycle; the show-count guard decides.
			return events
		reason = "received 0 events"
	except FillASeatAuthError as e:
		reason = str(e)

	if not login_backoff.can_try():
		raise Exception(login_backoff.hold_message())

	logger.info(f"FillASeat session not valid ({reason}), logging in")
	sessid = get_sessid(session, headers)
	login_response = login(session, headers, sessid, USERNAME, PASSWORD)
	if not is_login_successful(login_response):
		login_backoff.failed()
		raise Exception("login was rejected")
	login_backoff.succeeded()
	save_session_cookies(session)
	# Short random delay after login
	time.sleep(random.uniform(2, 5))
	return fetch_events(session, headers)

def scrape_fillaseat():
	"""One scrape cycle. Blocking (HTTP and database calls), so it runs in a
	worker thread. Returns (pending_alerts, warning): the alerts still to be
	delivered, and the show-count guard's warning if the scrape looked
	incomplete. Raises on failure."""
	events = fetch_events_logging_in_if_needed()

	# Process events, skipping rows without a usable ID or name
	current_shows = {}
	for event in events:
		event_id = str(event.get('e', ''))
		show_name = event.get('s')
		if not is_valid_show_id(event_id) or not show_name:
			logger.warning(f"Skipping FillASeat event with unexpected data (keys: {sorted(event)})")
			continue
		current_shows[event_id] = {
			'name': show_name,
			'url': f"https://www.fillaseatlasvegas.com/account/event_info.php?eid={event_id}",
			'image_url': f"https://static.fillaseat.com/images/events/{event_id}_std.jpg",
		}

	warning = tracker.record_scrape(current_shows)
	return tracker.pending_alerts(), warning

async def run_fillaseat_cycle():
	"""Scrape, record, then deliver any pending alerts and mark them sent."""
	try:
		pending, warning = await asyncio.to_thread(scrape_fillaseat)
	except Exception as e:
		logger.error(f"An error occurred in fillaseat_task: {e}", exc_info=True)
		message = failure_alerts.failure(e)
		if message:
			await send_discord_message(message)
		return

	if warning:
		# The show-count guard ignored this scrape's absences; it alerts on its own
		await send_discord_message(warning)
	else:
		recovered = failure_alerts.success()
		if recovered:
			await send_discord_message(recovered)

	if not pending:
		logger.info("No new shows found in this cycle")
		return
	# Small delay to allow new images to become available
	await asyncio.sleep(5)
	try:
		delivered = await notify_users_about_new_shows(pending)
	except Exception as e:
		# Nothing is marked as sent, so the alerts go out again next cycle
		logger.error(f"Failed to send FillASeat alerts: {e}", exc_info=True)
		message = failure_alerts.failure(f"sending alerts failed: {e}")
		if message:
			await send_discord_message(message_text=message)
		return
	try:
		await asyncio.to_thread(tracker.mark_alerted, delivered)
	except Exception as e:
		# The alerts stay pending and go out again next cycle
		logger.error(f"Failed to mark FillASeat alerts as sent: {e}", exc_info=True)

async def fillaseat_task_iteration():
	# Pick a fresh random wait before the next cycle
	fillaseat_task.change_interval(seconds=next_poll_seconds())

	current_time = datetime.now(PST_TIMEZONE)
	logger.info(f"FillASeat task started at {current_time.strftime('%Y-%m-%d %H:%M:%S PST')}")

	if in_scrape_window(current_time.hour):
		# Add a small chance to skip a cycle entirely to simulate a "break"
		if random.random() < 0.02:  # 2% chance to skip (take a break)
			logger.info("Taking a random break (skipping this cycle) to mimic human behavior.")
			return

		logger.info("Within scrape hours %s-%s PT, proceeding with scraping" % scrape_hours())

		await run_fillaseat_cycle()

	else:
		logger.info(f"Outside scrape hours (current: {current_time.hour}:00 PT), skipping scrape")

	logger.info("FillASeat task cycle completed")

@tasks.loop(seconds=POLL_MIN_SECONDS)
async def fillaseat_task():
	try:
		await fillaseat_task_iteration()
	except Exception as e:
		# Never let an error stop the loop for good; the next iteration retries
		logger.error(f"Unexpected error in FillASeat loop: {e}", exc_info=True)
		message = failure_alerts.failure(e)
		if message:
			await send_discord_message(message_text=message)
	finally:
		up = not failure_alerts.alerted
		message = "OK" if up else f"failing: {failure_alerts.last_error}"
		await asyncio.to_thread(heartbeat.beat, up, message)

@fillaseat_task.before_loop
async def before_fillaseat_task():
	logger.info("Waiting for FillASeat bot to be ready...")
	await bot.wait_until_ready()
	logger.info("FillASeat bot is ready, starting periodic task...")

# Add your slash commands here
@bot.slash_command(name="fillaseat_blacklist_add", description="Add a show to your FillASeat blacklist")
async def fillaseat_blacklist_add(ctx, show_id: str = discord.Option(description="Show ID to blacklist")):
	user_id = ctx.author.id
	try:
		show_name = db.get_fillaseat_all_shows_name(show_id)
		if show_name:
			db.add_fillaseat_user_blacklist(user_id, show_id)
			await ctx.respond(f"**`{show_name}`** has been added to your FillASeat blacklist.", ephemeral=True)
		else:
			await ctx.respond("Show ID not found in the FillASeat shows list. Please check the ID and try again.", ephemeral=True)
	except Exception as e:
		logger.error(f"Error adding show to FillASeat blacklist: {e}")
		await ctx.respond("An error occurred while adding to the FillASeat blacklist.", ephemeral=True)

@bot.slash_command(name="fillaseat_blacklist_remove", description="Remove a show from your FillASeat blacklist")
async def fillaseat_blacklist_remove(ctx, show_id: str = discord.Option(description="Show ID to remove from blacklist")):
	user_id = ctx.author.id
	try:
		# Look in the full history, so shows that are no longer listed can be removed too
		show_name = db.get_fillaseat_all_shows_name(show_id)
		if show_name:
			db.remove_fillaseat_user_blacklist(user_id, show_id)
			await ctx.respond(f"**`{show_name}`** has been removed from your FillASeat blacklist.", ephemeral=True)
		else:
			await ctx.respond("Show ID not found. Please check the ID and try again.", ephemeral=True)
	except Exception as e:
		logger.error(f"Error removing show from FillASeat blacklist: {e}")
		await ctx.respond("An error occurred while removing from the FillASeat blacklist.", ephemeral=True)

@bot.slash_command(name="fillaseat_blacklist_list", description="List all shows in your FillASeat blacklist")
async def fillaseat_blacklist_list(ctx):
	user_id = ctx.author.id
	try:
		show_names = db.get_fillaseat_user_blacklists_names(user_id)
		if show_names:
			await ctx.respond("Your FillASeat blacklisted shows:\n" + "\n".join(show_names), ephemeral=True)
		else:
			await ctx.respond("Your FillASeat blacklist is empty.", ephemeral=True)
	except Exception as e:
		logger.error(f"Error fetching FillASeat blacklist: {e}")
		await ctx.respond("An error occurred while fetching your FillASeat blacklist.", ephemeral=True)

@bot.slash_command(name="fillaseat_all_shows", description="List all FillASeat shows ever seen")
async def fillaseat_all_shows(ctx):
	try:
		all_shows = db.get_fillaseat_all_shows()
		if not all_shows:
			await ctx.respond("No shows found in the database.", ephemeral=True)
			return

		# Create embeds (Discord has a limit of 25 fields per embed)
		embeds = []
		current_embed = discord.Embed(title="All FillASeat Shows History", color=discord.Color.blue())
		field_count = 0
		
		for show in all_shows:
			if field_count == 25:  # Start a new embed when we hit the limit
				embeds.append(current_embed)
				current_embed = discord.Embed(title="All FillASeat Shows History (Continued)", color=discord.Color.blue())
				field_count = 0
			
			current_embed.add_field(
				name=f"{show['name']} (ID: {show['id']})",
				value="\u200b",  # Zero-width space as value
				inline=True
			)
			field_count += 1

		# Add the last embed if it has any fields
		if field_count > 0:
			embeds.append(current_embed)

		# Send all embeds
		for embed in embeds:
			await ctx.respond(embed=embed, ephemeral=True)
	except Exception as e:
		logger.error(f"Error fetching all FillASeat shows: {e}")
		await ctx.respond("An error occurred while fetching the shows.", ephemeral=True)

@bot.slash_command(name="fillaseat_current_shows", description="List currently available FillASeat shows")
async def fillaseat_current_shows(ctx):
	try:
		current_shows = db.get_fillaseat_current_shows()
		if not current_shows:
			await ctx.respond("No current shows available.", ephemeral=True)
			return

		# Create embeds (Discord has a limit of 25 fields per embed)
		embeds = []
		current_embed = discord.Embed(title="Currently Available FillASeat Shows", color=discord.Color.green())
		field_count = 0
		
		for show in current_shows:
			if field_count == 25:  # Start a new embed when we hit the limit
				embeds.append(current_embed)
				current_embed = discord.Embed(title="Currently Available FillASeat Shows (Continued)", color=discord.Color.green())
				field_count = 0
			
			# Add thumbnail if image exists and is accessible
			if show['image_url'] and field_count == 0:  # Only check first show in each embed
				try:
					image_response = session.head(show['image_url'], timeout=5)
					if image_response.status_code == 200:
						current_embed.set_thumbnail(url=show['image_url'])
				except Exception as e:
					logger.error(f"Error checking image for show {show['id']}: {e}")
			
			current_embed.add_field(
				name=f"{show['name']} (ID: {show['id']})",
				value="\u200b",  # Zero-width space as value
				inline=True
			)
			field_count += 1

		# Add the last embed if it has any fields
		if field_count > 0:
			embeds.append(current_embed)

		# Send all embeds
		for embed in embeds:
			await ctx.respond(embed=embed, ephemeral=True)
	except Exception as e:
		logger.error(f"Error fetching current FillASeat shows: {e}")
		await ctx.respond("An error occurred while fetching the shows.", ephemeral=True)

# Bot event handlers
@bot.event
async def on_ready():
	logger.info(f"FillASeat Bot logged in as {bot.user} (ID: {bot.user.id})")
	logger.info(f"Bot is connected to {len(bot.guilds)} guild(s)")
	for guild in bot.guilds:
		logger.info(f"  - {guild.name} (ID: {guild.id}) - {guild.member_count} members")
	
	if not fillaseat_task.is_running():
		logger.info("Starting FillASeat periodic task...")
		fillaseat_task.start()

@bot.event
async def on_connect():
	logger.info("FillASeat Bot connected to Discord")

@bot.event
async def on_disconnect():
	logger.info("FillASeat Bot disconnected from Discord (it reconnects on its own)")

@bot.event
async def on_resumed():
	logger.info("FillASeat Bot resumed connection to Discord")

# Start the task and run the bot
# logger.info("Starting FillASeat periodic task...")
# fillaseat_task.start()
if __name__ == "__main__":
	logger.info("Starting FillASeat Discord bot...")
	bot.run(DISCORD_BOT_TOKEN)
