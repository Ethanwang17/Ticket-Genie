"""Sends show alerts to the Discord channel, Pushover and user DMs, for both bots.

deliver_alerts returns the IDs whose alert reached the channel or Pushover;
only those are marked as alerted, so the rest are retried next cycle. DMs go
out only for delivered shows, and a failed DM (DMs closed) doesn't hold
anything back.

More than DIGEST_THRESHOLD alerts at once (a first run, or a big drop of new
shows) are sent as one digest instead of one message per show.
"""

import asyncio
import logging
import os

import discord

logger = logging.getLogger(__name__)

DIGEST_THRESHOLD = 10
EMBED_FIELD_LIMIT = 25


def alert_title(show_id, info):
	prefix = "🔁 Back: " if info.get("reason") == "back" else ""
	return f"{prefix}{info['name']} (Show ID: {show_id})"[:256]


def digest_embed(label, shows, color):
	new = sum(1 for info in shows.values() if info.get("reason") != "back")
	back = len(shows) - new
	parts = [f"{new} new" if new else "", f"{back} back" if back else ""]
	embed = discord.Embed(title=f"{label}: {', '.join(p for p in parts if p)}", color=color)
	items = list(shows.items())
	for show_id, info in items[:EMBED_FIELD_LIMIT]:
		embed.add_field(name=alert_title(show_id, info), value=f"[Open]({info['url']})", inline=False)
	if len(items) > EMBED_FIELD_LIMIT:
		embed.set_footer(text=f"…and {len(items) - EMBED_FIELD_LIMIT} more")
	return embed


def digest_text(shows):
	text = ", ".join(info["name"] for info in shows.values())
	return text if len(text) <= 1000 else text[:997] + "…"


def dm_only_user_id():
	"""For testing: set ALERT_DM_ONLY_USER_ID to one Discord user ID and DMs go
	to that user only. The channel post and Pushover are unchanged."""
	value = os.environ.get("ALERT_DM_ONLY_USER_ID", "").strip()
	if not value:
		return None
	if not value.isdigit():
		logger.error("ALERT_DM_ONLY_USER_ID must be a numeric Discord user ID; sending no DMs")
		return 0  # matches nobody, so a typo never DMs everyone
	return int(value)


async def _members(bot):
	only = dm_only_user_id()
	members = {}
	for guild in bot.guilds:
		async for member in guild.fetch_members(limit=None):
			if member.bot or (only is not None and member.id != only):
				continue
			members[member.id] = member
	if only is not None:
		logger.info(f"ALERT_DM_ONLY_USER_ID is set: DMs limited to {len(members)} user(s)")
	return list(members.values())


async def _send_dm(user, embed, view=None):
	try:
		if view:
			await user.send(embed=embed, view=view)
		else:
			await user.send(embed=embed)
		return True
	except discord.Forbidden:
		logger.warning(f"Cannot send DM to user {user.id}. They might have DMs disabled.")
	except Exception as e:
		logger.error(f"Error sending DM to user {user.id}: {e}")
	return False


async def deliver_alerts(bot, label, shows, *, send_channel, send_pushover, pushover_title,
						 blacklists_for, make_view, image_ok=None):
	"""Send alerts for shows ({id: {name, url, image_url, reason}}).

	send_channel(embeds=[...]) -> bool, async
	send_pushover(message, title, url, image_url) -> bool, blocking
	blacklists_for(show_ids) -> {user_id: set of show IDs}, blocking
	make_view(show_id, show_name, user_id) -> discord.ui.View for a DM
	image_ok(url) -> bool, blocking, optional check before showing an image

	Returns the set of IDs delivered to the channel or Pushover."""
	if not shows:
		return set()
	logger.info(f"Sending {len(shows)} {label} alerts")

	if len(shows) > DIGEST_THRESHOLD:
		delivered = await _send_digest(bot, label, shows, send_channel, send_pushover, pushover_title, blacklists_for)
		logger.info(f"{label}: digest of {len(shows)} alerts {'delivered' if delivered else 'not delivered'}")
		return delivered

	delivered = set()
	images = {}
	for show_id, info in shows.items():
		image = info.get("image_url")
		if image and image_ok is not None:
			try:
				if not await asyncio.to_thread(image_ok, image):
					image = None
			except Exception as e:
				logger.warning(f"Image check failed for {label} show {show_id}: {e}")
				image = None
		images[show_id] = image

		embed = discord.Embed(title=alert_title(show_id, info), url=info["url"], color=discord.Color.red())
		if image:
			embed.set_image(url=image)
		channel_ok = await send_channel(embeds=[embed])
		pushover_ok = await asyncio.to_thread(
			send_pushover, message=info["name"], title=pushover_title(info), url=info["url"], image_url=image,
		)
		if channel_ok or pushover_ok:
			delivered.add(show_id)
		else:
			logger.error(f"{label}: alert for show {show_id} not delivered; will retry next cycle")
		await asyncio.sleep(1)

	if not delivered:
		return delivered

	members = await _members(bot)
	blacklists = await asyncio.to_thread(blacklists_for, list(delivered))
	logger.info(f"{label}: sending DMs to up to {len(members)} users")
	for user in members:
		blocked = blacklists.get(user.id, set())
		for show_id in delivered:
			if show_id in blocked:
				continue
			info = shows[show_id]
			embed = discord.Embed(title=alert_title(show_id, info), url=info["url"])
			if images[show_id]:
				embed.set_image(url=images[show_id])
			await _send_dm(user, embed, make_view(show_id, info["name"], user.id))
			await asyncio.sleep(1)
	return delivered


async def _send_digest(bot, label, shows, send_channel, send_pushover, pushover_title, blacklists_for):
	channel_ok = await send_channel(embeds=[digest_embed(label, shows, discord.Color.red())])
	pushover_ok = await asyncio.to_thread(
		send_pushover, message=digest_text(shows), title=f"🎟️ {len(shows)} {label} alerts", url=None, image_url=None,
	)
	if not (channel_ok or pushover_ok):
		return set()

	members = await _members(bot)
	blacklists = await asyncio.to_thread(blacklists_for, list(shows))
	for user in members:
		blocked = blacklists.get(user.id, set())
		theirs = {show_id: info for show_id, info in shows.items() if show_id not in blocked}
		if theirs:
			await _send_dm(user, digest_embed(label, theirs, discord.Color.blurple()))
			await asyncio.sleep(1)
	return set(shows)
