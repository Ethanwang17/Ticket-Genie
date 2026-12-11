"""Exercise the delivery worker without contacting live providers."""

import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import notifications


NTFY_JOB = {
    "provider": "ntfy", "config": {"topic": "fixture-topic"},
    "site": "fillaseat", "show_id": "42", "reason": "dates",
    "recipient_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "mute_version": 1,
    "event": {"name": "Test show", "dates": ["Friday"], "url": "https://example.invalid/show",
              "image_url": "https://example.invalid/show.jpg"},
}
MUTE_URL = "https://example.invalid/functions/v1/mute-show"
SECRET = "test-secret-only-for-unit-tests-123"


class ProviderTests(unittest.TestCase):
    def test_ntfy_sends_one_actionable_notification(self):
        with patch("notifications.requests.post", return_value=SimpleNamespace(status_code=200, headers={})) as post:
            notifications.send_phone(NTFY_JOB, None, MUTE_URL, SECRET)
        post.assert_called_once()
        self.assertEqual(post.call_args.args, ("https://ntfy.sh/",))
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["title"], "FillASeat · New dates")
        self.assertEqual(payload["message"], "Test show\nFriday")
        self.assertEqual(payload["click"], NTFY_JOB["event"]["url"])
        self.assertEqual(payload["attach"], NTFY_JOB["event"]["image_url"])
        mute, manage = payload["actions"]
        self.assertEqual((mute["action"], mute["label"], mute["url"], mute["method"]),
                         ("http", "Mute this show", MUTE_URL, "POST"))
        self.assertIn("token", json.loads(mute["body"]))
        self.assertTrue(mute["clear"])
        # The website signs in with Pocket ID, so this link carries no recipient data.
        self.assertEqual(manage, {"action": "view", "label": "Manage muted shows",
                                  "url": "https://ticketgenie.ethanw.dev/"})

    def test_pushover_uses_recipient_key_and_site_application(self):
        job = {**NTFY_JOB, "provider": "pushover", "config": {"user_key": "recipient-fixture"}}
        ok = SimpleNamespace(status_code=200, headers={}, json=lambda: {"status": 1})
        with patch.dict(os.environ, {"TEST_PUSHOVER_API_TOKEN": "app-fixture"}), \
             patch("notifications.requests.post", return_value=ok) as post:
            notifications.send_phone(job, SimpleNamespace(pushover_token_env="TEST_PUSHOVER_API_TOKEN"),
                                     MUTE_URL, SECRET)
        self.assertEqual(post.call_args.kwargs["data"]["user"], "recipient-fixture")
        self.assertEqual(post.call_args.kwargs["data"]["token"], "app-fixture")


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
