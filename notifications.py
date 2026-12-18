"""Queue handoff and provider delivery for both ticket sites."""

import asyncio
import base64
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import hmac
import json
import logging
import os
import time
from urllib.parse import urlsplit
from uuid import uuid4

import discord
import requests


logger = logging.getLogger(__name__)
LABELS = {"houseseats": "House Seats", "fillaseat": "FillASeat"}
NTFY_SITE_EMOJIS = {"houseseats": "🏠", "fillaseat": "🎟️"}
NTFY_REASON_EMOJIS = {"new": "🚨", "back": "🔁", "dates": "🗓️"}
REASONS = {"new": "New show", "back": "Relisted", "dates": "New dates"}
MAX_ATTEMPTS = 8
# The Pocket ID website handles sign-in, so this link carries no recipient data.
MANAGE_MUTES_URL = "https://ticketgenie.ethanw.dev/"
# Pushover takes the image bytes itself, up to this size. https://pushover.net/api#attachments
PUSHOVER_ATTACHMENT_LIMIT = 5_242_880
IMAGE_DOWNLOAD_SECONDS = 15
IMAGE_SIGNATURES = (
    (b"\xff\xd8\xff", "image/jpeg", "jpg"),
    (b"\x89PNG\r\n\x1a\n", "image/png", "png"),
    (b"GIF87a", "image/gif", "gif"),
    (b"GIF89a", "image/gif", "gif"),
)


def queue_enabled():
    mode = os.environ.get("ALERT_DELIVERY_MODE", "legacy")
    if mode not in {"legacy", "queue"}:
        raise ValueError("ALERT_DELIVERY_MODE must be legacy or queue")
    return mode == "queue"


def rpc(db, name, **params):
    return db.client.rpc(name, params).execute().data


def enqueue_alerts(db, site, pending, date_alerts):
    for alerts in (pending, date_alerts):
        for show_id, info in alerts.items():
            rpc(
                db, "enqueue_notification",
                p_site=site,
                p_show_id=str(show_id),
                p_occurrence_id=info.get("occurrence_id"),
                p_performance_ids=info.get("performance_ids", []),
                p_dates=info.get("dates") or [],
            )


def _b64url(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def mint_mute_token(job, secret, now=None):
    claims = {
        "action": "mute-show",
        "id": str(uuid4()),
        "recipient": job["recipient_id"],
        "version": job["mute_version"],
        "site": job["site"],
        "show": job["show_id"],
        "exp": int(time.time() if now is None else now) + 7 * 24 * 60 * 60,
    }
    # The listing generation the alert was sent for. The database refuses the
    # action once the site has reused the show ID for a different listing.
    # A database from before migration 004 sends none, so the claim is omitted.
    if isinstance(job.get("generation"), int):
        claims["generation"] = job["generation"]
    body = _b64url(json.dumps(claims, separators=(",", ":")).encode())
    signature = hmac.digest(secret.encode(), body.encode(), hashlib.sha256)
    return f"{body}.{_b64url(signature)}"


class DeliveryFailure(Exception):
    def __init__(self, reason, *, retry=True, delay=0):
        super().__init__(reason)
        self.retry = retry
        self.delay = delay


def retry_after(value):
    if value:
        try:
            return max(0, min(86400, int(value)))
        except ValueError:
            try:
                seconds = (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
                return max(0, min(86400, int(seconds) + 1))
            except (ValueError, TypeError, OverflowError):
                pass
    return 0


def check_status(status, headers):
    if 200 <= status < 300:
        return
    raise DeliveryFailure(
        f"HTTP {status}",
        retry=status in {408, 425, 429} or status >= 500,
        delay=retry_after(headers.get("Retry-After")),
    )


def pushover_attachment(image_url, show_id=None):
    """Download a listing image for Pushover as (filename, bytes, MIME), or
    None when there is no usable image so the text alert still goes out. The
    download is streamed and stops once it passes Pushover's size limit."""
    if not image_url:
        return None
    reason = None
    try:
        # A plain request with no site session, as the legacy Pushover sender makes.
        with requests.get(image_url, timeout=5, stream=True) as response:
            declared = response.headers.get("Content-Length", "")
            if response.status_code != 200:
                reason = f"HTTP {response.status_code}"
            elif declared.isdigit() and int(declared) > PUSHOVER_ATTACHMENT_LIMIT:
                reason = "too large"
            else:
                deadline = time.monotonic() + IMAGE_DOWNLOAD_SECONDS
                body = bytearray()
                for chunk in response.iter_content(64 * 1024):
                    body += chunk
                    if len(body) > PUSHOVER_ATTACHMENT_LIMIT:
                        reason = "too large"
                        break
                    if time.monotonic() > deadline:
                        reason = "download too slow"
                        break
    except Exception as exc:
        # Exception text can include the image URL, so log only its type.
        reason = type(exc).__name__
    if reason is None:
        for signature, mime, extension in IMAGE_SIGNATURES:
            if body.startswith(signature):
                return f"show_image.{extension}", bytes(body), mime
        reason = "missing or unsupported image"
    logger.warning("Pushover image skipped for show %s: %s", show_id, reason)
    return None


def send_phone(job, kit, mute_url, mute_secret):
    event, config = job["event"], job["config"]
    site, reason = job["site"], job["reason"]
    dates = event.get("dates") or []
    message = "\n".join([event["name"], *dates])
    if job["provider"] == "ntfy":
        base_url = config.get("base_url")
        if not base_url:
            raise DeliveryFailure("Missing ntfy server URL", retry=False)
        endpoint = urlsplit(base_url)
        if endpoint.scheme != "https" or not endpoint.hostname or endpoint.username or endpoint.query or endpoint.fragment:
            raise DeliveryFailure("Invalid ntfy HTTPS base URL", retry=False)
        if not config.get("topic"):
            raise DeliveryFailure("Missing ntfy topic", retry=False)
        heading = f"{NTFY_REASON_EMOJIS[reason]} {REASONS[reason]} · {NTFY_SITE_EMOJIS[site]} {LABELS[site]}"
        ntfy_message = "\n".join([heading, *dates])
        payload = {
            "topic": config["topic"],
            "title": event["name"],
            "priority": 4,
            "message": ntfy_message.encode()[:950].decode(errors="ignore"),
            "click": event["url"],
            "actions": [{
                "action": "http",
                "label": "Mute this show",
                "url": mute_url,
                "method": "POST",
                "headers": {"Content-Type": "application/json"},
                "body": json.dumps({"token": mint_mute_token(job, mute_secret)}),
                "clear": True,
            }, {
                "action": "view",
                "label": "Manage muted shows",
                "url": MANAGE_MUTES_URL,
            }, {
                "action": "view",
                "label": "Open link",
                "url": event["url"],
            }],
        }
        if event.get("image_url"):
            payload["attach"] = event["image_url"]
        headers = {}
        if config.get("access_token"):
            headers["Authorization"] = f"Bearer {config['access_token']}"
        response = requests.post(base_url.rstrip("/") + "/", json=payload, headers=headers,
                                 timeout=(5, 15), allow_redirects=False)
    elif job["provider"] == "pushover":
        token = os.environ.get(kit.pushover_token_env)
        if not token or not config.get("user_key"):
            raise DeliveryFailure("Missing Pushover credentials", retry=False)
        attachment = pushover_attachment(event.get("image_url"), job.get("show_id"))
        title = f"{LABELS[site]} · {REASONS[reason]}"
        response = requests.post(
            "https://api.pushover.net/1/messages.json",
            data={"token": token, "user": config["user_key"], "title": title,
                  "message": message[:1024], "url": event["url"]},
            files={"attachment": attachment} if attachment else None,
            timeout=(5, 15), allow_redirects=False,
        )
    else:
        raise DeliveryFailure("Unknown notification provider", retry=False)
    check_status(response.status_code, response.headers)
    if job["provider"] == "pushover" and response.json().get("status") != 1:
        raise DeliveryFailure("Pushover rejected notification", retry=False)


async def deliver_job(db, kits, job, mute_url, mute_secret):
    args = {"p_id": job["id"], "p_claim": job["claim"]}
    destination = await asyncio.to_thread(rpc, db, "prepare_notification", **args)
    state, error, delay = "skipped", None, 0
    if destination is not None:
        try:
            kit = kits[destination["site"]]
            if destination["provider"] == "discord":
                from alerts import alert_embed

                if not kit.bot.is_ready():
                    raise DeliveryFailure("Discord is connecting")
                info = {**destination["event"], "reason": destination["reason"]}
                embed = alert_embed(destination["show_id"], info, info.get("image_url"))
                async with asyncio.timeout(30):
                    channel = await kit.bot.fetch_channel(kit.channel_id)
                    await channel.send(embed=embed)
            else:
                await asyncio.to_thread(send_phone, destination, kit, mute_url, mute_secret)
            state = "sent"
        except (discord.HTTPException, DeliveryFailure, requests.RequestException, TimeoutError) as exc:
            # Provider exception strings may contain URLs or credentials.
            if isinstance(exc, discord.HTTPException):
                try:
                    check_status(exc.status, exc.response.headers)
                except DeliveryFailure as failure:
                    exc = failure
            error = str(exc) if isinstance(exc, DeliveryFailure) else type(exc).__name__
            should_retry = not isinstance(exc, DeliveryFailure) or exc.retry
            if should_retry and job["attempts"] < MAX_ATTEMPTS:
                state = "pending"
                delay = max(getattr(exc, "delay", 0), min(900, 15 * 2 ** (job["attempts"] - 1)))
            else:
                state = "failed"
                logger.error("Delivery %s failed on %s: %s", job["id"], destination["provider"], error)
    finished = await asyncio.to_thread(
        rpc, db, "finish_notification", **args, p_state=state, p_error=error, p_delay=delay,
    )
    if not finished:
        logger.warning("Delivery %s lost its claim before completion", job["id"])


async def run_delivery_worker(db, kits):
    mute_secret = os.environ.get("NOTIFICATION_MUTE_SECRET", "")
    mute_url = os.environ["SUPABASE_URL"].rstrip("/") + "/functions/v1/mute-show"
    if len(mute_secret.encode()) < 32 or urlsplit(mute_url).scheme != "https":
        raise ValueError("Queue mode requires an HTTPS SUPABASE_URL and a 32-byte NOTIFICATION_MUTE_SECRET")
    while True:
        try:
            job = await asyncio.to_thread(rpc, db, "claim_notification")
            if job is not None:
                await deliver_job(db, kits, job, mute_url, mute_secret)
        except Exception as exc:
            # The lease allows recovery if the database is unreachable after a send.
            logger.error("Notification worker cycle failed: %s", type(exc).__name__)
            await asyncio.sleep(10)
        else:
            await asyncio.sleep(1 if job is not None else 5)
