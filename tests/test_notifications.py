"""Exercise the delivery worker without contacting live providers."""

import base64
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import requests

import notifications


NTFY_JOB = {
    "provider": "ntfy", "config": {"topic": "fixture-topic", "base_url": "https://ntfy.example.invalid"},
    "site": "fillaseat", "show_id": "42", "reason": "dates",
    "recipient_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "mute_version": 1,
    "event": {"name": "Test show", "dates": ["Friday"], "url": "https://example.invalid/show",
              "image_url": "https://example.invalid/show.jpg"},
}
MUTE_URL = "https://example.invalid/functions/v1/mute-show"
SECRET = "test-secret-only-for-unit-tests-123"


PUSHOVER_JOB = {**NTFY_JOB, "provider": "pushover", "config": {"user_key": "recipient-fixture"}}
JPEG = b"\xff\xd8\xff\xe0" + b"\0" * 16


class FakeImage:
    """A streamed image response that records how much of it was read."""

    def __init__(self, body, *, status=200, content_type="image/jpeg", content_length=None):
        self.body, self.status_code, self.read, self.closed = body, status, 0, False
        self.headers = {"Content-Type": content_type}
        if content_length is not None:
            self.headers["Content-Length"] = str(content_length)

    def iter_content(self, chunk_size):
        for start in range(0, len(self.body), chunk_size):
            chunk = self.body[start:start + chunk_size]
            self.read += len(chunk)
            yield chunk

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.closed = True


class ProviderTests(unittest.TestCase):
    def test_ntfy_sends_one_actionable_notification(self):
        with patch("notifications.requests.post", return_value=SimpleNamespace(status_code=200, headers={})) as post:
            notifications.send_phone({**NTFY_JOB, "reason": "back"}, None, MUTE_URL, SECRET)
        post.assert_called_once()
        self.assertEqual(post.call_args.args, ("https://ntfy.example.invalid/",))
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["title"], "Test show")
        self.assertEqual(payload["priority"], 4)
        self.assertEqual(payload["message"], "🔁 Relisted · 🎟️ FillASeat\nFriday")
        self.assertEqual(payload["click"], NTFY_JOB["event"]["url"])
        self.assertEqual(payload["attach"], NTFY_JOB["event"]["image_url"])
        mute, manage, open_link = payload["actions"]
        self.assertEqual((mute["action"], mute["label"], mute["url"], mute["method"]),
                         ("http", "Mute this show", MUTE_URL, "POST"))
        self.assertIn("token", json.loads(mute["body"]))
        self.assertTrue(mute["clear"])
        # The website signs in with Pocket ID, so this link carries no recipient data.
        self.assertEqual(open_link, {"action": "view", "label": "Open link",
                                     "url": NTFY_JOB["event"]["url"]})
        self.assertEqual(manage, {"action": "view", "label": "Manage muted shows",
                                  "url": "https://ticketgenie.ethanw.dev/"})

    def test_ntfy_without_a_server_url_fails_before_sending(self):
        for config in ({"topic": "t"}, {"topic": "t", "base_url": ""}, {"topic": "t", "access_token": "tok"}):
            with patch("notifications.requests.post") as post, \
                 self.assertRaises(notifications.DeliveryFailure) as caught:
                notifications.send_phone({**NTFY_JOB, "config": config}, None, MUTE_URL, SECRET)
            post.assert_not_called()
            self.assertFalse(caught.exception.retry)
            self.assertIn("Missing ntfy server URL", str(caught.exception))

    def test_ntfy_formats_new_shows_and_new_dates(self):
        ok = SimpleNamespace(status_code=200, headers={})
        cases = (
            ("new", [], "Test show", "🚨 New show · 🏠 House Seats"),
            ("dates", ["Friday", "Saturday"], "Test show", "🗓️ New dates · 🏠 House Seats\nFriday\nSaturday"),
        )
        for reason, dates, title, message in cases:
            with self.subTest(reason=reason), patch("notifications.requests.post", return_value=ok) as post:
                event = {**NTFY_JOB["event"], "dates": dates}
                job = {**NTFY_JOB, "site": "houseseats", "reason": reason, "event": event}
                notifications.send_phone(job, None, MUTE_URL, SECRET)
                payload = post.call_args.kwargs["json"]
                self.assertEqual((payload["title"], payload["message"]), (title, message))

    def decode_claims(self, token):
        body = token.split(".")[0]
        return json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))

    def test_mute_token_carries_the_listing_generation_when_the_database_supplies_it(self):
        token = notifications.mint_mute_token({**NTFY_JOB, "generation": 3}, SECRET, now=1_800_000_000)
        claims = self.decode_claims(token)
        self.assertEqual(claims["generation"], 3)
        self.assertEqual((claims["site"], claims["show"], claims["exp"]), ("fillaseat", "42", 1_800_000_000 + 604800))

    def test_mute_token_omits_generation_before_migration_004(self):
        # prepare_notification returns no generation from a database without migration 004
        self.assertNotIn("generation", self.decode_claims(notifications.mint_mute_token(NTFY_JOB, SECRET)))

    def test_ntfy_button_is_minted_for_the_generation_that_was_prepared(self):
        with patch("notifications.requests.post", return_value=SimpleNamespace(status_code=200, headers={})) as post:
            notifications.send_phone({**NTFY_JOB, "generation": 2}, None, MUTE_URL, SECRET)
        body = json.loads(post.call_args.kwargs["json"]["actions"][0]["body"])
        self.assertEqual(self.decode_claims(body["token"])["generation"], 2)

    def test_pushover_uses_recipient_key_and_site_application(self):
        post = self.send_pushover(FakeImage(JPEG))
        self.assertEqual(post.call_args.kwargs["data"]["user"], "recipient-fixture")
        self.assertEqual(post.call_args.kwargs["data"]["token"], "app-fixture")

    def send_pushover(self, image=None, *, image_error=None, job=None):
        job = job or PUSHOVER_JOB
        ok = SimpleNamespace(status_code=200, headers={}, json=lambda: {"status": 1})
        with patch.dict(os.environ, {"TEST_PUSHOVER_API_TOKEN": "app-fixture"}), \
             patch("notifications.requests.get", return_value=image, side_effect=image_error) as get, \
             patch("notifications.requests.post", return_value=ok) as post:
            notifications.send_phone(job, SimpleNamespace(pushover_token_env="TEST_PUSHOVER_API_TOKEN"),
                                     MUTE_URL, SECRET)
        post.assert_called_once()
        self.get = get
        return post

    def assert_text_only(self, post):
        self.assertIsNone(post.call_args.kwargs["files"])
        self.assertEqual(post.call_args.kwargs["data"], {
            "token": "app-fixture", "user": "recipient-fixture", "title": "FillASeat · New dates",
            "message": "Test show\nFriday", "url": PUSHOVER_JOB["event"]["url"],
        })

    def test_pushover_sends_listing_image_as_multipart_attachment(self):
        post = self.send_pushover(FakeImage(JPEG))
        self.assertEqual(self.get.call_args.args, (PUSHOVER_JOB["event"]["image_url"],))
        self.assertTrue(self.get.call_args.kwargs["stream"])
        self.assertEqual(post.call_args.args, ("https://api.pushover.net/1/messages.json",))
        self.assertEqual(post.call_args.kwargs["files"],
                         {"attachment": ("show_image.jpg", JPEG, "image/jpeg")})
        self.assertEqual(post.call_args.kwargs["data"]["title"], "FillASeat · New dates")
        self.assertEqual(post.call_args.kwargs["data"]["message"], "Test show\nFriday")
        self.assertEqual(post.call_args.kwargs["data"]["url"], PUSHOVER_JOB["event"]["url"])

    def test_pushover_detects_png_from_bytes(self):
        png = b"\x89PNG\r\n\x1a\n" + b"\0" * 16
        post = self.send_pushover(FakeImage(png, content_type="application/octet-stream"))
        self.assertEqual(post.call_args.kwargs["files"], {"attachment": ("show_image.png", png, "image/png")})

    def test_pushover_without_usable_image_sends_text_once(self):
        cases = {
            "download error": dict(image_error=requests.ConnectionError("https://example.invalid/show.jpg")),
            "missing image": dict(image=FakeImage(b"not found", status=404)),
            "empty body": dict(image=FakeImage(b"")),
            "not an image": dict(image=FakeImage(b"<html>login</html>", content_type="text/html")),
            "unsupported image": dict(image=FakeImage(b"RIFF\0\0\0\0WEBPVP8 ")),
        }
        for name, kwargs in cases.items():
            with self.subTest(name), self.assertLogs("notifications", "WARNING") as logs:
                post = self.send_pushover(**kwargs)
                self.assert_text_only(post)
                self.assertNotIn("example.invalid", "\n".join(logs.output))

    def test_pushover_without_image_url_skips_download(self):
        event = {key: value for key, value in PUSHOVER_JOB["event"].items() if key != "image_url"}
        post = self.send_pushover(job={**PUSHOVER_JOB, "event": event})
        self.get.assert_not_called()
        self.assert_text_only(post)

    def test_pushover_attachment_size_limit(self):
        limit = notifications.PUSHOVER_ATTACHMENT_LIMIT
        self.assertEqual(limit, 5_242_880)
        at_limit = JPEG + b"\0" * (limit - len(JPEG))
        post = self.send_pushover(FakeImage(at_limit))
        self.assertEqual(len(post.call_args.kwargs["files"]["attachment"][1]), limit)

        # One byte over stops streaming without reading the rest of the body.
        over = FakeImage(at_limit + b"\0" * (limit + 1))
        with self.assertLogs("notifications", "WARNING"):
            post = self.send_pushover(over)
        self.assert_text_only(post)
        self.assertLessEqual(over.read, limit + 64 * 1024)
        self.assertTrue(over.closed)

        # A declared oversize body is refused before any of it is read.
        declared = FakeImage(at_limit, content_length=limit + 1)
        with self.assertLogs("notifications", "WARNING"):
            post = self.send_pushover(declared)
        self.assert_text_only(post)
        self.assertEqual(declared.read, 0)


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_retry_after_only_requeues_the_failed_job(self):
        jobs = {"fillaseat": SimpleNamespace()}
        claimed = {"id": 7, "claim": "claim", "attempts": 1}
        with patch("notifications.rpc", side_effect=[NTFY_JOB, True]) as rpc, \
             patch("notifications.send_phone", side_effect=notifications.DeliveryFailure("HTTP 429", delay=120)):
            await notifications.deliver_job(None, jobs, claimed, MUTE_URL, SECRET)
        self.assertEqual(rpc.call_args.kwargs,
                         {"p_id": 7, "p_claim": "claim", "p_state": "pending", "p_error": "HTTP 429", "p_delay": 120})

    async def test_muted_job_is_skipped_without_contacting_provider(self):
        with patch("notifications.rpc", side_effect=[None, True]) as rpc, \
             patch("notifications.send_phone") as send:
            await notifications.deliver_job(None, {}, {"id": 8, "claim": "other", "attempts": 1}, MUTE_URL, SECRET)
        send.assert_not_called()
        self.assertEqual(rpc.call_args.kwargs["p_state"], "skipped")

    async def test_discord_backup_does_not_use_the_phone_provider(self):
        channel = SimpleNamespace(send=AsyncMock())
        kit = SimpleNamespace(channel_id=123, bot=SimpleNamespace(is_ready=lambda: True,
                                                                 fetch_channel=AsyncMock(return_value=channel)))
        destination = {**NTFY_JOB, "provider": "discord"}
        with patch("notifications.rpc", side_effect=[destination, True]) as rpc, \
             patch("notifications.send_phone") as send:
            await notifications.deliver_job(None, {"fillaseat": kit},
                                            {"id": 9, "claim": "discord", "attempts": 1}, MUTE_URL, SECRET)
        channel.send.assert_awaited_once()
        send.assert_not_called()
        self.assertEqual(rpc.call_args.kwargs["p_state"], "sent")
