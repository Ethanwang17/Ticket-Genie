"""Tests for alerts.deliver_alerts. Discord, Pushover and the database are
replaced by recorders; nothing is sent."""

import asyncio
import os
import types
import unittest
from unittest.mock import patch

import discord

import alerts
from tests.support import shows


class FakeUser:
    bot = False

    def __init__(self, user_id, dms_open=True):
        self.id = user_id
        self.dms_open = dms_open
        self.dms = []

    async def send(self, embed=None, view=None):
        if not self.dms_open:
            raise discord.Forbidden(types.SimpleNamespace(status=403, reason="closed"), "DMs closed")
        self.dms.append(embed.title)


class FakeGuild:
    def __init__(self, members):
        self.members = members

    async def fetch_members(self, limit=None):
        for member in self.members:
            yield member


class DeliverAlertsTests(unittest.TestCase):
    def setUp(self):
        self.users = [FakeUser(1), FakeUser(2)]
        self.bot = types.SimpleNamespace(guilds=[FakeGuild(self.users)])
        self.channel_calls, self.pushover_calls = [], []
        self.channel_ok = True
        self.pushover_ok = True
        self.blacklists = {}
        sleep = patch.object(alerts.asyncio, "sleep", side_effect=lambda *_: asyncio.sleep(0))
        sleep.start()
        self.addCleanup(sleep.stop)

    async def send_channel(self, embeds=None, message_text=None):
        self.channel_calls.append([e.title for e in embeds])
        return self.channel_ok

    def send_pushover(self, message, title, url, image_url):
        self.pushover_calls.append(title)
        return self.pushover_ok

    def deliver(self, pending):
        return asyncio.run(alerts.deliver_alerts(
            self.bot, "House Seats", pending,
            send_channel=self.send_channel,
            send_pushover=self.send_pushover,
            pushover_title=lambda info: "back" if info.get("reason") == "back" else "new",
            blacklists_for=lambda ids: self.blacklists,
            make_view=lambda *_: None,
        ))

    def pending(self, *ids, reason="new"):
        result = shows(*ids)
        for info in result.values():
            info["reason"] = reason
        return result

    def test_each_show_goes_to_channel_pushover_and_dms(self):
        delivered = self.deliver(self.pending("1", "2"))
        self.assertEqual(delivered, {"1", "2"})
        self.assertEqual(len(self.channel_calls), 2)
        self.assertEqual(len(self.pushover_calls), 2)
        self.assertEqual(len(self.users[0].dms), 2)

    def test_nothing_delivered_when_channel_and_pushover_both_fail(self):
        self.channel_ok = self.pushover_ok = False
        delivered = self.deliver(self.pending("1"))
        self.assertEqual(delivered, set())
        self.assertEqual(self.users[0].dms, [])  # no DMs for an alert that will be retried

    def test_one_working_service_is_enough(self):
        self.channel_ok = False
        self.assertEqual(self.deliver(self.pending("1")), {"1"})

    def test_blacklisted_shows_are_not_dmed(self):
        self.blacklists = {1: {"1"}}
        self.deliver(self.pending("1", "2"))
        self.assertEqual(len(self.users[0].dms), 1)
        self.assertEqual(len(self.users[1].dms), 2)

    def test_closed_dms_dont_block_delivery(self):
        self.users[0].dms_open = False
        self.assertEqual(self.deliver(self.pending("1")), {"1"})
        self.assertEqual(len(self.users[1].dms), 1)

    def test_many_alerts_become_one_digest(self):
        many = self.pending(*[str(n) for n in range(alerts.DIGEST_THRESHOLD + 5)])
        delivered = self.deliver(many)
        self.assertEqual(delivered, set(many))
        self.assertEqual(len(self.channel_calls), 1)
        self.assertEqual(len(self.pushover_calls), 1)
        self.assertEqual(len(self.users[0].dms), 1)

    def test_back_alerts_are_labelled(self):
        self.deliver(self.pending("1", reason="back"))
        self.assertTrue(self.channel_calls[0][0].startswith("🔁 Relisted:"))
        self.assertEqual(self.pushover_calls, ["back"])

    def test_dm_only_user_setting_limits_dms_to_that_user(self):
        with patch.dict(os.environ, {"ALERT_DM_ONLY_USER_ID": "2"}):
            delivered = self.deliver(self.pending("1"))
        self.assertEqual(delivered, {"1"})
        self.assertEqual(len(self.channel_calls), 1)  # channel post unchanged
        self.assertEqual(self.users[0].dms, [])
        self.assertEqual(len(self.users[1].dms), 1)

    def test_invalid_dm_only_user_setting_dms_nobody(self):
        with patch.dict(os.environ, {"ALERT_DM_ONLY_USER_ID": "me"}):
            self.deliver(self.pending("1"))
        self.assertEqual(self.users[0].dms + self.users[1].dms, [])

    def test_digest_caps_fields_at_discord_limit(self):
        embed = alerts.digest_embed("X", self.pending(*[str(n) for n in range(40)]), discord.Color.red())
        self.assertEqual(len(embed.fields), alerts.EMBED_FIELD_LIMIT)
        self.assertIn("15 more", embed.footer.text)


if __name__ == "__main__":
    unittest.main()
