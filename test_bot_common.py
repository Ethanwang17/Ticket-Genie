"""Tests for bot_common: the permanent blacklist button, Pushover sending,
slash command registration and environment checks. Discord and Pushover are
replaced, so nothing is contacted."""

import asyncio
import os
import types
import unittest
from unittest.mock import patch

import discord
import requests

import bot_common
from bot_common import BotKit, require_int_env


class FakeDB:
    def __init__(self):
        self.blacklisted = []
        self.names = {"9207": "Eternal Whitney"}

    def get_houseseats_all_shows_name(self, show_id):
        return self.names.get(show_id)

    def add_houseseats_user_blacklist(self, user_id, show_id):
        self.blacklisted.append((user_id, show_id))

    get_fillaseat_all_shows_name = get_houseseats_all_shows_name
    add_fillaseat_user_blacklist = add_houseseats_user_blacklist


class FakeResponse:
    def __init__(self):
        self.messages = []

    async def send_message(self, text, ephemeral=False):
        self.messages.append(text)


def make_interaction(custom_id, user_id=42, kind=discord.InteractionType.component):
    return types.SimpleNamespace(
        type=kind, data={"custom_id": custom_id},
        user=types.SimpleNamespace(id=user_id), response=FakeResponse(),
    )


def make_kit(site="houseseats", prefix=""):
    # discord.Bot needs an event loop to exist when it is created
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    bot = discord.Bot(intents=discord.Intents.default(), loop=loop)
    db = FakeDB()
    kit = BotKit(bot, db, site=site, label="House Seats", channel_id=1,
                 pushover_token_env="TEST_PUSHOVER_TOKEN", command_prefix=prefix)
    return kit, bot, db


class BlacklistButtonTests(unittest.TestCase):
    def test_button_carries_the_show_id(self):
        kit, _, _ = make_kit()

        async def build():
            return kit.blacklist_view("9207", "Eternal Whitney", 42)

        view = asyncio.run(build())
        self.assertEqual(view.children[0].custom_id, "houseseats:blacklist:9207")

    def test_parse_new_and_old_button_ids(self):
        kit, _, _ = make_kit()
        self.assertEqual(kit.parse_blacklist_button("houseseats:blacklist:9207"), "9207")
        self.assertEqual(kit.parse_blacklist_button("blacklist_9207_42"), "9207")  # old House Seats DMs
        self.assertIsNone(kit.parse_blacklist_button("fillaseat:blacklist:9207"))
        self.assertIsNone(kit.parse_blacklist_button("houseseats:blacklist:abc"))
        self.assertIsNone(kit.parse_blacklist_button("something_else"))

    def test_old_style_ids_are_only_for_house_seats(self):
        kit, _, _ = make_kit(site="fillaseat", prefix="fillaseat_")
        self.assertIsNone(kit.parse_blacklist_button("blacklist_9207_42"))

    def test_click_blacklists_the_show_for_whoever_clicked(self):
        kit, _, db = make_kit()
        interaction = make_interaction("houseseats:blacklist:9207", user_id=7)
        asyncio.run(kit._on_interaction(interaction))
        self.assertEqual(db.blacklisted, [(7, "9207")])
        self.assertIn("Eternal Whitney", interaction.response.messages[0])
        self.assertIn("/blacklist_remove 9207", interaction.response.messages[0])

    def test_other_interactions_are_ignored(self):
        kit, _, db = make_kit()
        for interaction in (make_interaction("something_else"),
                            make_interaction("houseseats:blacklist:9207", kind=discord.InteractionType.application_command)):
            asyncio.run(kit._on_interaction(interaction))
            self.assertEqual(interaction.response.messages, [])
        self.assertEqual(db.blacklisted, [])

    def test_listener_is_registered_on_the_bot(self):
        kit, bot, _ = make_kit()
        self.assertIn(kit._on_interaction, bot._event_handlers.get("on_interaction", []))


class PushoverTests(unittest.TestCase):
    def setUp(self):
        self.kit, _, _ = make_kit()

    def test_not_configured_returns_false_without_a_request(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(bot_common.requests, "post") as post:
            self.assertFalse(self.kit.send_pushover("hi"))
        post.assert_not_called()

    def test_sends_with_image_and_reports_success(self):
        env = {"PUSHOVER_USER_KEY": "u", "TEST_PUSHOVER_TOKEN": "t"}
        image = types.SimpleNamespace(status_code=200, content=b"img")
        ok = types.SimpleNamespace(raise_for_status=lambda: None)
        with patch.dict(os.environ, env), patch.object(bot_common.requests, "get", return_value=image), \
                patch.object(bot_common.requests, "post", return_value=ok) as post:
            self.assertTrue(self.kit.send_pushover("hi", title="T", url="https://x", image_url="https://img"))
        kwargs = post.call_args.kwargs
        self.assertEqual(kwargs["data"]["token"], "t")
        self.assertIn("attachment", kwargs["files"])
        self.assertEqual(kwargs["timeout"], bot_common.HTTP_TIMEOUT)

    def test_failure_returns_false(self):
        env = {"PUSHOVER_USER_KEY": "u", "TEST_PUSHOVER_TOKEN": "t"}
        with patch.dict(os.environ, env), \
                patch.object(bot_common.requests, "post", side_effect=requests.Timeout("slow")):
            self.assertFalse(self.kit.send_pushover("hi"))


class CommandTests(unittest.TestCase):
    def registered(self, site, prefix, all_cmd):
        kit, bot, _ = make_kit(site=site, prefix=prefix)
        kit.register_commands(all_shows_command=all_cmd)
        return sorted(c.name for c in bot.pending_application_commands)

    def test_house_seats_command_names_are_unchanged(self):
        self.assertEqual(self.registered("houseseats", "", "houseseats_all_shows"), sorted([
            "blacklist_add", "blacklist_remove", "blacklist_list", "houseseats_all_shows", "current_shows"]))

    def test_fillaseat_command_names_are_unchanged(self):
        self.assertEqual(self.registered("fillaseat", "fillaseat_", "fillaseat_all_shows"), sorted([
            "fillaseat_blacklist_add", "fillaseat_blacklist_remove", "fillaseat_blacklist_list",
            "fillaseat_all_shows", "fillaseat_current_shows"]))


class RequireIntEnvTests(unittest.TestCase):
    def test_reads_numbers_and_explains_missing_values(self):
        with patch.dict(os.environ, {"X_ID": "123"}):
            self.assertEqual(require_int_env("X_ID"), 123)
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "X_ID"):
                require_int_env("X_ID")


if __name__ == "__main__":
    unittest.main()
