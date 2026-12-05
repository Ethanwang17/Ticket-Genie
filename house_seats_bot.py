import os
import time
import logging
import asyncio
import discord
from discord.ext import tasks
import requests
import re
from discord.ui import Button, View
import pytz
from datetime import datetime
import random
import html
from supabase_client import SupabaseDB
from scraper_common import (
	POLL_MIN_SECONDS, FailureAlerts, LoginBackoff, ReturningShowFilter, ShowCountGuard, cookie_path,
	is_valid_show_id, load_cookies, next_poll_seconds, page_headers, pick_shows_to_alert, save_cookies, xhr_headers,
)

# environment variables
HOUSESEATS_EMAIL = os.environ.get('HOUSESEATS_EMAIL')
HOUSESEATS_PASSWORD = os.environ.get('HOUSESEATS_PASSWORD')
DISCORD_BOT_TOKEN = os.environ.get('HOUSESEATS_DISCORD_BOT_TOKEN')
DISCORD_CHANNEL_ID = int(os.environ.get('HOUSESEATS_DISCORD_CHANNEL_ID'))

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

# Add Pushover notification function
def send_pushover_notification(message, title=None, url=None, image_url=None):
    user_key = os.environ.get('PUSHOVER_USER_KEY')
    api_token = os.environ.get('HOUSESEATS_PUSHOVER_API_TOKEN')
    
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

# Initialize Discord bot with necessary intents and application commands
intents = discord.Intents.default()
intents.guilds = True
intents.members = True
bot = discord.Bot(intents=intents)

# Add this constant with the other environment variables
PST_TIMEZONE = pytz.timezone('America/Los_Angeles')

# Initialize Supabase DB
logger.info("Connecting to Supabase database...")
db = SupabaseDB()
logger.info("Supabase database connection established")

def get_existing_shows():
	logger.info("Retrieving existing shows from database...")
	existing = db.get_houseseats_existing_shows()
	logger.info(f"Retrieved {len(existing)} existing shows")
	return existing

def replace_current_houseseats_shows(shows):
	logger.info(f"Updating current HouseSeats shows in database ({len(shows)} listed)")
	db.replace_houseseats_current_shows(shows)

def add_to_houseseats_all_shows(shows):
	logger.info(f"Adding {len(shows)} shows to HouseSeats all shows history")
	db.add_to_houseseats_all_shows(shows)
	logger.info("Shows added to history successfully")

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
show_count_guard = ShowCountGuard("HouseSeats")
returning_show_filter = ReturningShowFilter("HouseSeats")
login_backoff = LoginBackoff("HouseSeats")
failure_alerts = FailureAlerts("HouseSeats")

# Whether the shows endpoint splits its list into pages (via start=). Unknown
# until a fetch asks for a second page. page_size is the first page's length at
# that check: when paged, later cycles only ask for more after a full first
# page; when not paged, the check runs again once the list grows past it.
houseseats_paging = None
houseseats_page_size = None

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
	global houseseats_paging, houseseats_page_size

	shows = fetch_page(session, 0)
	if not shows:
		raise HouseSeatsEmptyList("Shows request returned no shows")

	if houseseats_paging is False:
		if len(shows) <= houseseats_page_size:
			return shows
		# The list has grown since we decided it isn't paged; check again
		logger.info(f"HouseSeats list grew to {len(shows)} shows; checking again whether it is paged")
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

def post_to_channel(message):
	"""Send a message from the worker thread to the Discord channel."""
	if message:
		asyncio.run_coroutine_threadsafe(send_discord_message(message_text=message), bot.loop)

def scrape_and_process():
	logger.info("Starting HouseSeats scrape and process cycle")

	try:
		shows = fetch_shows_logging_in_if_needed(get_session())
		logger.info(f"Found {len(shows)} shows on HouseSeats page")
		
		# Create dictionary for scraped shows
		scraped_shows_dict = {}
		for show_id, show_name in shows:
			show_name = html.unescape(show_name.strip())
			if not is_valid_show_id(show_id):
				logger.warning(f"Skipping HouseSeats row with unexpected ID {show_id!r}")
				continue
			if show_name and 'See All Dates' not in show_name:
				show_url = f"{HOUSESEATS_SHOW_URL}?showid={show_id}"
				image_url = f"{HOUSESEATS_IMG_URL}{show_id}.jpg"
				
				scraped_shows_dict[show_id] = {
					'name': show_name,
					'url': show_url,
					'image_url': image_url
				}

		logger.info(f"Processed {len(scraped_shows_dict)} valid HouseSeats shows")

		# Raises on a database error, so a failed read never looks like "no shows"
		existing_shows = get_existing_shows()

		# Don't let an empty or partial scrape replace the stored shows
		accept, alert = show_count_guard.check(len(scraped_shows_dict), len(existing_shows))
		if not accept:
			post_to_channel(alert)
			return

		# Decide what's new before the history is updated
		known_ids = db.get_houseseats_known_ids(scraped_shows_dict.keys())
		new_show_ids = pick_shows_to_alert(scraped_shows_dict.keys(), existing_shows.keys(), known_ids, returning_show_filter)
		new_shows = {show_id: scraped_shows_dict[show_id] for show_id in new_show_ids}
		logger.info(f"Found {len(new_shows)} new shows out of {len(scraped_shows_dict)} total shows")

		add_to_houseseats_all_shows(scraped_shows_dict)
		replace_current_houseseats_shows(scraped_shows_dict)
		logger.info("Database updated successfully")
		post_to_channel(failure_alerts.success())

		# Notify users via DMs if there are new shows
		if new_shows:
			logger.info("New shows found! Starting user notifications...")
			asyncio.run_coroutine_threadsafe(
				notify_users_about_new_shows(new_shows),
				bot.loop
			)
		else:
			logger.info("No new shows found in this cycle")

	except Exception as e:
		logger.error(f"An error occurred in HouseSeats scraping: {e}", exc_info=True)
		post_to_channel(failure_alerts.failure(e))
	finally:
		logger.info("HouseSeats scrape and process cycle completed")

# Modify the BlacklistButton class to include show_name
class BlacklistButton(Button):
	def __init__(self, show_id: str, show_name: str, user_id: int):
		super().__init__(
			label="🚫 Blacklist Show",
			style=discord.ButtonStyle.primary,
			custom_id=f"blacklist_{show_id}_{user_id}"  # Unique custom_id
		)
		self.show_id = show_id
		self.show_name = show_name  # Store the show name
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
				db.add_houseseats_user_blacklist(interaction.user.id, self.show_id)
				await interaction.followup.send(
					f"**`{self.show_name}`** has been added to your blacklist.",
					ephemeral=True
				)
			except Exception as e:
				logger.error(f"Error adding show to blacklist: {e}")
				await interaction.followup.send(
					"An error occurred while adding to the blacklist.",
					ephemeral=True
				)

		except Exception as e:
			logger.error(f"Error in BlacklistButton callback: {e}")

active_views = []

async def notify_users_about_new_shows(new_shows):
	logger.info(f"Notifying users about {len(new_shows)} new HouseSeats shows")

	# Send public notification to the main channel
	for show_id, show_info in new_shows.items():
		embed = discord.Embed(
			title=f"{show_info['name']} (Show ID: {show_id})",
			url=show_info['url'],
			color=discord.Color.red()
		)
		if show_info['image_url']:
			embed.set_image(url=show_info['image_url'])
		
		await send_discord_message(embeds=[embed])

		# Send Pushover notification
		await asyncio.to_thread(
			send_pushover_notification,
			message=f"{show_info['name']}",
			title="🎟️ House Seats Alert",
			url=show_info['url'],
			image_url=show_info.get('image_url')
		)

		logger.info(f"Posted HouseSeats show to channel: {show_info['name']}")
		# Add a short delay to respect rate limits
		await asyncio.sleep(1)

	# Continue with existing DM notification logic...
	logger.info("Gathering users for DM notifications...")
	users_to_notify = set()
	for guild in bot.guilds:
		async for member in guild.fetch_members(limit=None):
			if not member.bot:
				users_to_notify.add(member)

	logger.info(f"Found {len(users_to_notify)} users to potentially notify")

	# Fetch blacklists
	user_blacklists = await asyncio.to_thread(db.get_houseseats_user_blacklists_for_shows, list(new_shows.keys()))
	logger.info(f"Retrieved blacklists for {len(user_blacklists)} users")

	# Iterate over users and send DMs excluding blacklisted shows
	for user in users_to_notify:
		blacklisted_show_ids = user_blacklists.get(user.id, set())
		shows_to_notify = {show_id: info for show_id, info in new_shows.items() if show_id not in blacklisted_show_ids}
		if shows_to_notify:
			for show_id, show_info in shows_to_notify.items():
				embed = discord.Embed(
					title=f"{show_info['name']} (Show ID: {show_id})",
					url=show_info['url']
				)
				if show_info['image_url']:
					embed.set_image(url=show_info['image_url'])
				
				# Create a view with the blacklist button
				view = View(timeout=3600)  # 1 hour timeout
				blacklist_button = BlacklistButton(show_id, show_info['name'], user.id)  # Pass show_name
				view.add_item(blacklist_button)

				# Keep a reference to the view
				active_views.append(view)
				
				# Optionally, remove the view from active_views after timeout
				async def remove_view_after_timeout(view):
					await asyncio.sleep(view.timeout)
					if view in active_views:
						active_views.remove(view)
				
				asyncio.create_task(remove_view_after_timeout(view))

				# Send the message with the view
				await send_user_dm(user, embed, view)
				await asyncio.sleep(1)

	logger.info("Completed HouseSeats show notifications to all users")

@tasks.loop(seconds=POLL_MIN_SECONDS)
async def scraping_task():
	# Pick a fresh random wait before the next cycle
	scraping_task.change_interval(seconds=next_poll_seconds())

	# Get current time in PST
	current_time = datetime.now(PST_TIMEZONE)
	logger.info(f"HouseSeats task started at {current_time.strftime('%Y-%m-%d %H:%M:%S PST')}")
	
	# Check if current time is between 6 AM and 5 PM PST
	if 6 <= current_time.hour < 17:
		logger.info("Within operating hours (6 AM - 5 PM PST), proceeding with scraping")
		await asyncio.to_thread(scrape_and_process)
	else:
		logger.info(f"Outside operating hours (current: {current_time.hour}:00 PST), skipping scrape")
	
	logger.info("HouseSeats task cycle completed")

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
	logger.warning("HouseSeats Bot disconnected from Discord")

@bot.event
async def on_resumed():
	logger.info("HouseSeats Bot resumed connection to Discord")

# Start the task when the bot is ready
# logger.info("Starting HouseSeats periodic scraping task...")
# scraping_task.start()

@bot.slash_command(name="blacklist_add", description="Add a show to your blacklist")
async def blacklist_add(ctx, show_id: str = discord.Option(description="Show ID to blacklist")):
	user_id = ctx.author.id
	try:
		# CHANGE: Fetch the show name from the all_shows table instead of shows
		show_name = db.get_houseseats_all_shows_name(show_id)
		if show_name:
			db.add_houseseats_user_blacklist(user_id, show_id)
			await ctx.respond(f"**`{show_name}`** has been added to your blacklist.", ephemeral=True)
		else:
			# CHANGE: Updated error message to specify all_shows
			await ctx.respond("Show ID not found in the all shows list. Please check the ID and try again.", ephemeral=True)
	except Exception as e:
		logger.error(f"Error adding show to blacklist: {e}")
		await ctx.respond("An error occurred while adding to the blacklist.", ephemeral=True)

@bot.slash_command(name="blacklist_remove", description="Remove a show from your blacklist")
async def blacklist_remove(ctx, show_id: str = discord.Option(description="Show ID to remove from blacklist")):
	user_id = ctx.author.id
	try:
		# Fetch the show name from the database
		show_name = db.get_houseseats_current_shows_name(show_id)
		if show_name:
			db.remove_houseseats_user_blacklist(user_id, show_id)
			await ctx.respond(f"**`{show_name}`** has been removed from your blacklist.", ephemeral=True)
		else:
			await ctx.respond("Show ID not found. Please check the ID and try again.", ephemeral=True)
	except Exception as e:
		logger.error(f"Error removing show from blacklist: {e}")
		await ctx.respond("An error occurred while removing from the blacklist.", ephemeral=True)

@bot.slash_command(name="blacklist_list", description="List all shows in your blacklist")
async def blacklist_list(ctx):
	user_id = ctx.author.id
	try:
		# Fetch show names based on show_ids from all shows table
		show_names = db.get_houseseats_user_blacklists_names(user_id)
		if show_names:
			await ctx.respond("Your blacklisted shows:\n" + "\n".join(show_names), ephemeral=True)
		else:
			await ctx.respond("Your blacklist is empty.", ephemeral=True)
	except Exception as e:
		logger.error(f"Error fetching blacklist: {e}")
		await ctx.respond("An error occurred while fetching your blacklist.", ephemeral=True)

@bot.slash_command(name="houseseats_all_shows", description="List all shows ever seen")
async def houseseats_all_shows(ctx):
	try:
		shows = db.get_houseseats_all_shows()
		
		if not shows:
			await ctx.respond("No shows found in the database.", ephemeral=True)
			return

		# Create embeds (Discord has a limit of 25 fields per embed)
		embeds = []
		current_embed = discord.Embed(title="All Shows History", color=discord.Color.blue())
		field_count = 0
		
		for show in shows:
			if field_count == 25:  # Start a new embed when we hit the limit
				embeds.append(current_embed)
				current_embed = discord.Embed(title="All Shows History (Continued)", color=discord.Color.blue())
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
		logger.error(f"Error fetching all shows: {e}")
		await ctx.respond("An error occurred while fetching the shows.", ephemeral=True)

@bot.slash_command(name="current_shows", description="List currently available shows")
async def current_shows(ctx):
	try:
		shows = db.get_houseseats_current_shows()
		
		if not shows:
			await ctx.respond("No current shows available.", ephemeral=True)
			return

		# Create embeds (Discord has a limit of 25 fields per embed)
		embeds = []
		current_embed = discord.Embed(title="Currently Available Shows", color=discord.Color.green())
		field_count = 0
		
		for show in shows:
			if field_count == 25:  # Start a new embed when we hit the limit
				embeds.append(current_embed)
				current_embed = discord.Embed(title="Currently Available Shows (Continued)", color=discord.Color.green())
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
		logger.error(f"Error fetching current shows: {e}")
		await ctx.respond("An error occurred while fetching the shows.", ephemeral=True)

# Run the bot
if __name__ == "__main__":
	logger.info("Starting HouseSeats Discord bot...")
	bot.run(DISCORD_BOT_TOKEN)
