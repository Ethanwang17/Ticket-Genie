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
	POLL_MIN_SECONDS, FailureAlerts, LoginBackoff, ReturningShowFilter, ShowCountGuard, cookie_path,
	is_valid_show_id, load_cookies, next_poll_seconds, page_headers, pick_shows_to_alert, save_cookies, xhr_headers,
)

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

show_count_guard = ShowCountGuard("FillASeat")
returning_show_filter = ReturningShowFilter("FillASeat")
login_backoff = LoginBackoff("FillASeat")
failure_alerts = FailureAlerts("FillASeat")

# One fixed set of page headers for the life of the process
headers = page_headers(referer=LOGIN_PAGE_URL)

# Add Pushover notification function
def send_pushover_notification(message, title=None, url=None, image_url=None):
    user_key = os.environ.get('PUSHOVER_USER_KEY')
    api_token = os.environ.get('FILLASEAT_PUSHOVER_API_TOKEN')
    
    if not user_key or not api_token:
        # Silently return if keys aren't set to avoid log spam
        return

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
    except Exception as e:
        logger.error(f"Failed to send Pushover notification: {e}")

# Initialize Discord bot
intents = discord.Intents.default()
intents.guilds = True
intents.members = True
bot = discord.Bot(intents=intents)

# Initialize Supabase DB
logger.info("Connecting to Supabase database...")
db = SupabaseDB()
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

def replace_current_fillaseat_shows(shows):
	logger.info(f"Updating current FillASeat shows in database ({len(shows)} listed)")
	db.replace_fillaseat_current_shows(shows)

async def send_discord_message(message_text=None, embeds=None):
	try:
		channel = await bot.fetch_channel(DISCORD_CHANNEL_ID)
		if channel is None:
			logger.error(f"Channel with ID {DISCORD_CHANNEL_ID} not found.")
			return
		if embeds:
			await channel.send(content=message_text, embeds=embeds)
		else:
			await channel.send(content=message_text)
		logger.info("Discord message sent successfully!")
	except Exception as e:
		logger.error(f"Failed to send Discord message. Error: {e}")

async def send_user_dm(user: discord.User, embed: discord.Embed, view: View = None):
	try:
		if view:
			await user.send(embed=embed, view=view)
		else:
			await user.send(embed=embed)
		logger.info(f"Sent DM to user {user.id}")
	except discord.Forbidden:
		logger.warning(f"Cannot send DM to user {user.id}. They might have DMs disabled.")
	except Exception as e:
		logger.error(f"Error sending DM to user {user.id}: {e}")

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

def add_to_fillaseat_all_shows(shows):
	logger.info(f"Adding {len(shows)} shows to FillASeat all shows history")
	db.add_to_fillaseat_all_shows(shows)
	logger.info("Shows added to history successfully")

def get_existing_shows():
	return db.get_fillaseat_existing_shows()

async def notify_users_about_new_shows(new_shows):
	if not new_shows:
		logger.info("No new FillASeat shows to notify about")
		return

	logger.info(f"Notifying users about {len(new_shows)} new FillASeat shows")
	# Send notifications to the channel
	for show_id, show_info in new_shows.items():
		embed = discord.Embed(
			title=f"{show_info['name']} (Show ID: {show_id})",
			url=show_info['url'],
			color=discord.Color.red()
		)
		if show_info['image_url']:
			# Validate image URL before setting
			try:
				image_response = await asyncio.to_thread(session.head, show_info['image_url'], timeout=5)
				if image_response.status_code == 200:
					embed.set_image(url=show_info['image_url'])
				else:
					logger.warning(f"Image not available for show {show_id}: {image_response.status_code}")
			except Exception as e:
				logger.error(f"Error checking image for show {show_id}: {e}")
		
		await send_discord_message(embeds=[embed])

		# Send Pushover notification
		await asyncio.to_thread(
			send_pushover_notification,
			message=f"{show_info['name']}",
			title="🎟️ Fill A Seat Alert",
			url=show_info['url'],
			image_url=show_info.get('image_url')
		)

		logger.info(f"Posted FillASeat show to channel: {show_info['name']}")
		await asyncio.sleep(1)

	# Get users to notify
	logger.info("Gathering users for DM notifications...")
	users_to_notify = set()
	for guild in bot.guilds:
		async for member in guild.fetch_members(limit=None):
			if not member.bot:
				users_to_notify.add(member)

	# Get blacklists and send DMs
	logger.info(f"Found {len(users_to_notify)} users to potentially notify")
	user_blacklists = await asyncio.to_thread(db.get_fillaseat_user_blacklists_for_shows, list(new_shows.keys()))
	logger.info(f"Retrieved blacklists for {len(user_blacklists)} users")

	for user in users_to_notify:
		blacklisted_show_ids = user_blacklists.get(user.id, set())
		shows_to_notify = {show_id: info for show_id, info in new_shows.items() 
						  if show_id not in blacklisted_show_ids}
		
		for show_id, show_info in shows_to_notify.items():
			embed = discord.Embed(
				title=f"{show_info['name']} (Show ID: {show_id})",
				url=show_info['url']
			)
			if show_info['image_url']:
				embed.set_image(url=show_info['image_url'])
			
			view = View(timeout=3600)
			view.add_item(BlacklistButton(show_id, show_info['name'], user.id))
			
			await send_user_dm(user, embed, view)
			await asyncio.sleep(1)

	logger.info("Completed FillASeat show notifications to all users")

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
	worker thread. Returns (new_shows, alert_message); new_shows is None when the
	show-count guard held the scrape back. Raises on failure."""
	events = fetch_events_logging_in_if_needed()

	# Process events, skipping rows without a usable ID or name
	current_shows = {}
	for event in events:
		event_id = str(event.get('e', ''))
		show_name = event.get('s')
		if not is_valid_show_id(event_id) or not show_name:
			logger.warning(f"Skipping FillASeat event with unexpected data (keys: {sorted(event)})")
			continue
		show_url = f"https://www.fillaseatlasvegas.com/account/event_info.php?eid={event_id}"
		image_url = f"https://static.fillaseat.com/images/events/{event_id}_std.jpg"

		current_shows[event_id] = {
			'name': show_name,
			'url': show_url,
			'image_url': image_url
		}

	# Raises on a database error, so a failed read never looks like "no shows"
	existing_shows = get_existing_shows()

	# Don't let an empty or partial scrape replace the stored shows
	accept, alert = show_count_guard.check(len(current_shows), len(existing_shows))
	if not accept:
		return None, alert

	# Decide what's new before the history is updated
	known_ids = db.get_fillaseat_known_ids(current_shows.keys())
	new_show_ids = pick_shows_to_alert(current_shows.keys(), existing_shows.keys(), known_ids, returning_show_filter)
	new_shows = {show_id: current_shows[show_id] for show_id in new_show_ids}
	logger.info(f"Found {len(new_shows)} new shows out of {len(current_shows)} total shows")

	# Update database
	add_to_fillaseat_all_shows(current_shows)
	replace_current_fillaseat_shows(current_shows)
	return new_shows, None

@tasks.loop(seconds=POLL_MIN_SECONDS)
async def fillaseat_task():
	# Pick a fresh random wait before the next cycle
	fillaseat_task.change_interval(seconds=next_poll_seconds())

	current_time = datetime.now(PST_TIMEZONE)
	logger.info(f"FillASeat task started at {current_time.strftime('%Y-%m-%d %H:%M:%S PST')}")

	start_hour = 6
	end_hour = 17

	if start_hour <= current_time.hour < end_hour:
		# Add a small chance to skip a cycle entirely to simulate a "break"
		if random.random() < 0.02:  # 2% chance to skip (take a break)
			logger.info("Taking a random break (skipping this cycle) to mimic human behavior.")
			return

		logger.info("Within operating hours (6 AM - 5 PM PST), proceeding with scraping")

		try:
			new_shows, alert = await asyncio.to_thread(scrape_fillaseat)
			if new_shows is None:
				# The show-count guard held this scrape back; it alerts on its own
				if alert:
					await send_discord_message(alert)
			else:
				recovered = failure_alerts.success()
				if recovered:
					await send_discord_message(recovered)

			# Notify users about new shows
			if new_shows:
				logger.info("New shows found! Preparing notifications...")
				# Add small delay to allow images to become available
				await asyncio.sleep(5)
				await notify_users_about_new_shows(new_shows)
			else:
				logger.info("No new shows found in this cycle")

		except Exception as e:
			logger.error(f"An error occurred in fillaseat_task: {e}", exc_info=True)
			message = failure_alerts.failure(e)
			if message:
				await send_discord_message(message)

	else:
		logger.info(f"Outside operating hours (current: {current_time.hour}:00 PST), skipping scrape")

	logger.info("FillASeat task cycle completed")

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
		show_name = db.get_fillaseat_current_shows_name(show_id)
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
	logger.warning("FillASeat Bot disconnected from Discord")

@bot.event
async def on_resumed():
	logger.info("FillASeat Bot resumed connection to Discord")

# Start the task and run the bot
# logger.info("Starting FillASeat periodic task...")
# fillaseat_task.start()
if __name__ == "__main__":
	logger.info("Starting FillASeat Discord bot...")
	bot.run(DISCORD_BOT_TOKEN)
