"""Sends show alerts to the Discord channel, Pushover and user DMs, for both bots.

deliver_alerts returns the IDs whose alert reached the channel or Pushover;
only those are marked as alerted, so the rest are retried next cycle. DMs go
out only for delivered shows, and a failed DM (DMs closed) doesn't hold
anything back.

More than DIGEST_THRESHOLD alerts at once (a first run, or a big drop of new
shows) are sent as one digest instead of one message per show.

An alert's info has a 'reason': 'new', 'back' or 'dates' (an already listed
show added dates), and optionally 'dates', a list of date labels to show.
"""

import asyncio
import logging
import os

import discord

logger = logging.getLogger(__name__)

DIGEST_THRESHOLD = 10
EMBED_FIELD_LIMIT = 25


TITLE_PREFIXES = {"back": "🔁 Relisted: ", "dates": "📅 New dates: "}


def alert_title(show_id, info):
	prefix = TITLE_PREFIXES.get(info.get("reason"), "")
	return f"{prefix}{info['name']} (Show ID: {show_id})"[:256]


def dates_text(info, separator="\n"):
	"""The show's dates for an alert, if it has any ('dates' list of labels)."""
	return separator.join(info.get("dates") or [])


def alert_embed(show_id, info, image, color=None):
	embed = discord.Embed(
		title=alert_title(show_id, info), url=info["url"],
		description=dates_text(info)[:4000] or None, color=color,
	)
	if image:
		embed.set_image(url=image)
	return embed


def digest_embed(label, shows, color):
	reasons = [info.get("reason") for info in shows.values()]
	counts = [(reasons.count("new"), "new"), (reasons.count("back"), "relisted"), (reasons.count("dates"), "with new dates")]
	parts = [f"{n} {word}" for n, word in counts if n]
	embed = discord.Embed(title=f"{label}: {', '.join(parts) or f'{len(shows)} alerts'}", color=color)
	items = list(shows.items())
	for show_id, info in items[:EMBED_FIELD_LIMIT]:
		dates = dates_text(info, ", ")
		value = f"[Open]({info['url']})" + (f" · {dates}" if dates else "")
		embed.add_field(name=alert_title(show_id, info), value=value[:1024], inline=False)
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

		channel_ok = await send_channel(embeds=[alert_embed(show_id, info, image, discord.Color.red())])
		dates = dates_text(info)
		pushover_ok = await asyncio.to_thread(
			send_pushover, message=info["name"] + (f"\n{dates}" if dates else ""),
			title=pushover_title(info), url=info["url"], image_url=image,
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
			embed = alert_embed(show_id, info, images[show_id])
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


async def deliver_and_mark(label, alerts, *, notify, mark, failure_alerts, send_message):
	"""Send alerts with notify(alerts) -> delivered IDs, then mark(delivered)
	in a worker thread. A failure leaves them pending for the next cycle.
	Returns True only if both steps worked."""
	try:
		delivered = await notify(alerts)
	except Exception as e:
		logger.error(f"Failed to send {label} alerts: {e}", exc_info=True)
		message = failure_alerts.failure(f"sending alerts failed: {e}")
		if message:
			await send_message(message_text=message)
		return False
	try:
		await asyncio.to_thread(mark, delivered)
	except Exception as e:
		logger.error(f"Failed to mark {label} alerts as sent: {e}", exc_info=True)
		return False
	return True
