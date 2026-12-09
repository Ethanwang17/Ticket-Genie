"""Discord and Pushover pieces shared by both bots: posting to the bot's
channel, sending Pushover notifications, the permanent "Blacklist" button on
alert DMs, and the slash commands.

Each bot creates one BotKit with its own names and settings.
"""

import asyncio
import logging
import os
import re

import discord
import requests
from discord.ui import Button, View

logger = logging.getLogger(__name__)

# (connect timeout, read timeout) in seconds
HTTP_TIMEOUT = (10, 30)
EMBED_FIELD_LIMIT = 25


def require_int_env(name):
	"""Read a whole-number environment variable, with a clear error if it is
	missing or not a number (instead of a bare TypeError at import)."""
	value = os.environ.get(name, "").strip()
	if not value.isdigit():
		raise RuntimeError(f"Environment variable {name} must be set to a numeric Discord ID")
	return int(value)


class BotKit:
	def __init__(self, bot, db, *, site, label, channel_id, pushover_token_env, command_prefix, blacklist=True):
		"""
		site: 'houseseats' or 'fillaseat' (table prefix and button ID prefix)
		label: name shown to users, e.g. 'House Seats'
		command_prefix: '' for House Seats (/blacklist_add) or 'fillaseat_'
		"""
		self.bot = bot
		self.db = db
		self.site = site
		self.label = label
		self.channel_id = channel_id
		self.pushover_token_env = pushover_token_env
		self.command_prefix = command_prefix
		self._button_prefix = f"{site}:blacklist:"
		self.blacklist = blacklist
		if blacklist:
			bot.add_listener(self._on_interaction, "on_interaction")

	def _db(self, name):
		"""The SupabaseDB method for this site, e.g. get_houseseats_all_shows."""
		return getattr(self.db, name.format(site=self.site))

	# --- Channel and Pushover ---

	async def send_channel(self, message_text=None, embeds=None):
		"""Post to the bot's channel. Returns True if it was sent."""
		try:
			channel = await self.bot.fetch_channel(self.channel_id)
			if embeds:
				await channel.send(content=message_text, embeds=embeds)
			else:
				await channel.send(content=message_text)
			logger.info(f"{self.label}: Discord message sent")
			return True
		except Exception as e:
			logger.error(f"{self.label}: failed to send Discord message: {e}")
			return False

	def send_pushover(self, message, title=None, url=None, image_url=None):
		"""Blocking. Returns True if Pushover accepted it, False if it failed or
		isn't configured."""
		user_key = os.environ.get("PUSHOVER_USER_KEY")
		api_token = os.environ.get(self.pushover_token_env)
		if not user_key or not api_token:
			return False

		data = {"token": api_token, "user": user_key, "message": message}
		if title:
			data["title"] = title
		if url:
			data["url"] = url

		files = {}
		if image_url:
			try:
				# Pushover needs the image bytes; it can't fetch a URL itself
				image = requests.get(image_url, timeout=5)
				if image.status_code == 200:
					files["attachment"] = ("show_image.jpg", image.content, "image/jpeg")
			except Exception as e:
				logger.warning(f"{self.label}: could not download image for Pushover: {e}")

		try:
			response = requests.post(
				"https://api.pushover.net/1/messages.json",
				data=data,
				files=files or None,
				timeout=HTTP_TIMEOUT,
			)
			response.raise_for_status()
			logger.info(f"Pushover notification sent: {title}")
			return True
		except Exception as e:
			logger.error(f"{self.label}: failed to send Pushover notification: {e}")
			return False

	# --- Permanent blacklist button ---

	def blacklist_view(self, show_id, show_name, user_id):
		"""The view for an alert DM. Its button carries the show ID in its
		custom_id, and clicks are handled by _on_interaction, so the button keeps
		working after any time and after restarts. The View object itself is only
		needed to send the button; it times out at once so py-cord doesn't keep
		one per DM in memory (the button stays on the message)."""
		view = View(timeout=1)
		view.add_item(Button(
			label="🚫 Blacklist Show",
			style=discord.ButtonStyle.secondary,
			custom_id=f"{self._button_prefix}{show_id}",
		))
		return view

	def parse_blacklist_button(self, custom_id):
		"""The show ID from a blacklist button's custom_id, or None.

		Also understands House Seats buttons sent before this change
		(blacklist_<show>_<user>), so their old DMs start working again."""
		if custom_id.startswith(self._button_prefix):
			show_id = custom_id[len(self._button_prefix):]
			return show_id if show_id.isdigit() else None
		if self.site == "houseseats":
			match = re.fullmatch(r"blacklist_(\d+)_\d+", custom_id)
			if match:
				return match.group(1)
		return None

	async def _on_interaction(self, interaction):
		if interaction.type != discord.InteractionType.component:
			return
		show_id = self.parse_blacklist_button((interaction.data or {}).get("custom_id", ""))
		if show_id is None:
			return
		try:
			show_name = await asyncio.to_thread(self._db("get_{site}_all_shows_name"), show_id)
			await asyncio.to_thread(self._db("add_{site}_user_blacklist"), interaction.user.id, show_id)
			name = show_name or f"Show {show_id}"
			await interaction.response.send_message(
				f"**`{name}`** has been added to your {self.label} blacklist. "
				f"To undo it, use /{self.command_prefix}blacklist_remove {show_id}.",
				ephemeral=True,
			)
		except Exception as e:
			logger.error(f"{self.label}: blacklist button failed for show {show_id}: {e}", exc_info=True)
			try:
				await interaction.response.send_message("Sorry, that didn't work. Please try again.", ephemeral=True)
			except Exception:
				pass

	# --- Slash commands ---

	async def _respond_with_show_list(self, ctx, shows, title, color):
		"""One embed per message, 25 shows per embed (Discord's field limit)."""
		for start in range(0, len(shows), EMBED_FIELD_LIMIT):
			chunk = shows[start:start + EMBED_FIELD_LIMIT]
			embed = discord.Embed(title=title if start == 0 else f"{title} (continued)", color=color)
			for show in chunk:
				embed.add_field(name=f"{show['name']} (ID: {show['id']})"[:256], value="​", inline=True)
			await ctx.respond(embed=embed, ephemeral=True)

	def register_commands(self, all_shows_command):
		"""Register the slash commands. Names match what the bots always used:
		/{prefix}blacklist_add, _remove, _list, /{prefix}current_shows and
		/{all_shows_command}."""
		prefix, label = self.command_prefix, self.label
		run = asyncio.to_thread

		if self.blacklist:
			@self.bot.slash_command(name=f"{prefix}blacklist_add", description=f"Add a show to your {label} blacklist")
			async def blacklist_add(ctx, show_id: str = discord.Option(description="Show ID to blacklist")):
				try:
					show_name = await run(self._db("get_{site}_all_shows_name"), show_id)
					if not show_name:
						await ctx.respond("Show ID not found. Please check the ID and try again.", ephemeral=True)
						return
					await run(self._db("add_{site}_user_blacklist"), ctx.author.id, show_id)
					await ctx.respond(f"**`{show_name}`** has been added to your {label} blacklist.", ephemeral=True)
				except Exception as e:
					logger.error(f"{label}: error adding to blacklist: {e}")
					await ctx.respond("An error occurred while adding to the blacklist.", ephemeral=True)

			@self.bot.slash_command(name=f"{prefix}blacklist_remove", description=f"Remove a show from your {label} blacklist")
			async def blacklist_remove(ctx, show_id: str = discord.Option(description="Show ID to remove from blacklist")):
				try:
					# The full history, so shows that are no longer listed can be removed too
					show_name = await run(self._db("get_{site}_all_shows_name"), show_id)
					if not show_name:
						await ctx.respond("Show ID not found. Please check the ID and try again.", ephemeral=True)
						return
					await run(self._db("remove_{site}_user_blacklist"), ctx.author.id, show_id)
					await ctx.respond(f"**`{show_name}`** has been removed from your {label} blacklist.", ephemeral=True)
				except Exception as e:
					logger.error(f"{label}: error removing from blacklist: {e}")
					await ctx.respond("An error occurred while removing from the blacklist.", ephemeral=True)

			@self.bot.slash_command(name=f"{prefix}blacklist_list", description=f"List all shows in your {label} blacklist")
			async def blacklist_list(ctx):
				try:
					names = await run(self._db("get_{site}_user_blacklists_names"), ctx.author.id)
					if names:
						await ctx.respond(f"Your {label} blacklisted shows:\n" + "\n".join(names), ephemeral=True)
					else:
						await ctx.respond(f"Your {label} blacklist is empty.", ephemeral=True)
				except Exception as e:
					logger.error(f"{label}: error fetching blacklist: {e}")
					await ctx.respond("An error occurred while fetching your blacklist.", ephemeral=True)

		@self.bot.slash_command(name=all_shows_command, description=f"List all {label} shows ever seen")
		async def all_shows(ctx):
			try:
				shows = await run(self._db("get_{site}_all_shows"))
				if not shows:
					await ctx.respond("No shows found in the database.", ephemeral=True)
					return
				await self._respond_with_show_list(ctx, shows, f"All {label} Shows History", discord.Color.blue())
			except Exception as e:
				logger.error(f"{label}: error fetching all shows: {e}")
				await ctx.respond("An error occurred while fetching the shows.", ephemeral=True)

		@self.bot.slash_command(name=f"{prefix}current_shows", description=f"List currently available {label} shows")
		async def current_shows(ctx):
			try:
				shows = await run(self._db("get_{site}_current_shows"))
				if not shows:
					await ctx.respond("No current shows available.", ephemeral=True)
					return
				await self._respond_with_show_list(ctx, shows, f"Currently Available {label} Shows", discord.Color.green())
			except Exception as e:
				logger.error(f"{label}: error fetching current shows: {e}")
				await ctx.respond("An error occurred while fetching the shows.", ephemeral=True)
