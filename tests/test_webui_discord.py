"""Web UI Discord REST effects with native payloads and synthetic recipients only."""
import base64
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, AsyncMock, PropertyMock

import discord
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'Scripts'))
from webui import app


class TestWebUIDiscord(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"DISCORD_TOKEN": "synthetic-token"})
        env.start()
        self.addCleanup(env.stop)

    @patch("discord.Client.fetch_channel", new_callable=AsyncMock)
    @patch("discord.Client.application_info", new_callable=AsyncMock)
    @patch("discord.Client.login", new_callable=AsyncMock)
    @patch("discord.Client.close", new_callable=AsyncMock)
    def test_get_discord_recipients_endpoint(self, mock_close, mock_login, mock_bot_info, mock_get_channel):
        mock_bot_info.return_value = SimpleNamespace(
            owner=SimpleNamespace(id=999888777, name="BotOwnerGuy", display_name="Bot Owner"), team=None)
        mock_get_channel.return_value = SimpleNamespace(id=123456, name="audiobook-chat")

        with TestClient(app) as client:
            res = client.get("/api/discord/recipients")
            self.assertEqual(res.status_code, 200)
            data = res.json()
            self.assertTrue(data["bot_configured"])
            self.assertIsNotNone(data["owner"])
            self.assertEqual(data["owner"]["id"], "999888777")
            self.assertEqual(data["owner"]["username"], "BotOwnerGuy")
            self.assertIsInstance(data["enrolled_users"], list)
            self.assertIsInstance(data["channels"], list)

    @patch("discord.User.send", new_callable=AsyncMock)
    @patch("discord.Client.fetch_user", new_callable=AsyncMock)
    @patch("discord.Client.application_info", new_callable=AsyncMock)
    @patch("discord.Client.login", new_callable=AsyncMock)
    @patch("discord.Client.close", new_callable=AsyncMock)
    def test_send_recap_to_owner(self, mock_close, mock_login, mock_bot_info, mock_fetch_user, mock_send):
        mock_bot_info.return_value = SimpleNamespace(
            owner=SimpleNamespace(id=123456789, name="SuperOwner"), team=None)
        mock_fetch_user.return_value = SimpleNamespace(send=mock_send)
        mock_send.return_value = SimpleNamespace(id=987654321012345678)
        async def inspect_send(**kwargs):
            self.assertFalse(kwargs["file"].fp.closed)
            self.assertEqual(kwargs["file"].fp.read(), base64.b64decode(payload["image_base64"].split(",", 1)[1]))
            return mock_send.return_value
        mock_send.side_effect = inspect_send

        payload = {
            "image_base64": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==",
            "target_type": "owner",
            "start_date": "2025-01-01",
            "end_date": "2025-01-31",
            "stats_summary": {
                "total_time": "12h 30m",
                "streak": "5 days",
                "top_day": "2025-01-15 (3h 0m)",
                "top_book": "Oathbringer",
                "top_author": "Brandon Sanderson"
            },
            "message": "Custom test note"
        }

        with TestClient(app) as client:
            res = client.post("/api/send-recap", json=payload)
            self.assertEqual(res.status_code, 200)
            data = res.json()
            self.assertTrue(data["success"])
            self.assertEqual(data["recipient_id"], "123456789")
            self.assertEqual(data["message_id"], "987654321012345678")

            # Verify mock calls
            mock_fetch_user.assert_awaited_once_with(123456789)
            mock_send.assert_called_once()
            call_kwargs = mock_send.call_args.kwargs
            self.assertIsInstance(call_kwargs["embed"], discord.Embed)
            self.assertEqual(call_kwargs["content"], "Custom test note")
            embed_dict = call_kwargs["embed"].to_dict()
            self.assertEqual(embed_dict["title"], "📊 Dynamic Listening Recap")
            self.assertEqual(embed_dict["image"]["url"], "attachment://listening-recap.png")
            self.assertIsInstance(call_kwargs["file"], discord.File)
            self.assertEqual(call_kwargs["file"].filename, "listening-recap.png")
            self.assertEqual(len(embed_dict["fields"]), 5)
            self.assertEqual(embed_dict["color"], discord.Colour.teal().value)
            self.assertTrue(embed_dict["footer"]["text"].endswith(" | Dynamic Recap"))
            mock_close.assert_awaited_once()

    @patch("discord.User.send", new_callable=AsyncMock)
    @patch("discord.Client.fetch_user", new_callable=AsyncMock)
    @patch("discord.Client.login", new_callable=AsyncMock)
    @patch("discord.Client.close", new_callable=AsyncMock)
    def test_send_recap_to_user(self, mock_close, mock_login, mock_fetch_user, mock_send):
        mock_fetch_user.return_value = SimpleNamespace(send=mock_send)
        mock_send.return_value = SimpleNamespace(id=987654321012345679)

        payload = {
            "image_base64": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==",
            "target_type": "user",
            "target_id": "987654321098765432",
            "message": "Enjoy your listening recap!"
        }

        with TestClient(app) as client:
            res = client.post("/api/send-recap", json=payload)
            self.assertEqual(res.status_code, 200)
            data = res.json()
            self.assertTrue(data["success"])
            self.assertEqual(data["recipient_id"], "987654321098765432")
            mock_fetch_user.assert_awaited_once_with(987654321098765432)
            self.assertEqual(data["message_id"], "987654321012345679")
            mock_send.assert_awaited_once()
            mock_close.assert_awaited_once()

    @patch("discord.TextChannel.send", new_callable=AsyncMock)
    @patch("discord.Client.fetch_user", new_callable=AsyncMock)
    @patch("discord.Client.login", new_callable=AsyncMock)
    @patch("discord.Client.close", new_callable=AsyncMock)
    @patch("discord.Client.fetch_channel", new_callable=AsyncMock)
    def test_send_recap_to_channel(self, mock_channel, mock_close, mock_login, mock_fetch_user, mock_send):
        mock_send.return_value = SimpleNamespace(id=987654321012345680)
        mock_channel.return_value = SimpleNamespace(send=mock_send)

        payload = {
            "image_base64": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==",
            "target_type": "channel",
            "target_id": "112233445566778899",
            "message": "Here is the channel recap!"
        }

        with TestClient(app) as client:
            res = client.post("/api/send-recap", json=payload)
            self.assertEqual(res.status_code, 200)
            data = res.json()
            self.assertTrue(data["success"])
            self.assertEqual(data["recipient_id"], "112233445566778899")
            # Channel delivery does not look up a user
            mock_fetch_user.assert_not_called()
            mock_send.assert_called_once()
            call_kwargs = mock_send.call_args.kwargs
            mock_channel.assert_awaited_once_with(112233445566778899)
            self.assertEqual(call_kwargs["content"], "Here is the channel recap!")
            self.assertEqual(data["message_id"], "987654321012345680")
            mock_close.assert_awaited_once()

    @patch("discord.Client.close", new_callable=AsyncMock)
    @patch("discord.Client.login", new_callable=AsyncMock)
    def test_send_recap_closes_client_on_login_failure(self, mock_login, mock_close):
        mock_login.side_effect = RuntimeError("synthetic login failure")
        with patch.dict(os.environ, {"DISCORD_TOKEN": "synthetic-token"}):
            with TestClient(app) as client:
                res = client.post("/api/send-recap", json={
                    "image_base64": "aW1hZ2U=", "target_type": "user", "target_id": "123"
                })
        self.assertEqual(res.status_code, 500)
        self.assertIn("Failed to authenticate bot token", res.json()["detail"])
        mock_close.assert_awaited_once()

    @patch("discord.Client.close", new_callable=AsyncMock)
    @patch("discord.Client.login", new_callable=AsyncMock)
    @patch("discord.Client.fetch_user", new_callable=AsyncMock)
    def test_send_recap_closes_client_and_stream_on_send_failure(self, mock_user, mock_login, mock_close):
        attachments = []

        async def fail_send(**kwargs):
            attachment = kwargs["file"]
            self.assertIsInstance(attachment, discord.File)
            self.assertFalse(attachment.fp.closed)
            self.assertEqual(attachment.fp.read(), b"image")
            attachments.append(attachment)
            raise RuntimeError("synthetic send failure")

        mock_user.return_value = SimpleNamespace(send=AsyncMock(side_effect=fail_send))
        with patch.dict(os.environ, {"DISCORD_TOKEN": "synthetic-token"}):
            with TestClient(app) as client:
                res = client.post("/api/send-recap", json={
                    "image_base64": "aW1hZ2U=", "target_type": "user", "target_id": "123"
                })
        self.assertEqual(res.status_code, 500)
        self.assertIn("Failed to send Discord message", res.json()["detail"])
        self.assertEqual(len(attachments), 1)
        self.assertTrue(attachments[0].fp.closed)
        mock_close.assert_awaited_once()

    def test_send_recap_missing_token_or_invalid_payload(self):
        # Missing token
        if "DISCORD_TOKEN" in os.environ:
            del os.environ["DISCORD_TOKEN"]

        with TestClient(app) as client:
            res = client.post("/api/send-recap", json={"image_base64": "fake", "target_type": "owner"})
            self.assertEqual(res.status_code, 400)
            self.assertIn("DISCORD_TOKEN", res.json()["detail"])

        os.environ["DISCORD_TOKEN"] = "fake_token"
        with TestClient(app) as client:
            # Invalid base64
            res = client.post("/api/send-recap", json={"image_base64": "!!!not-valid-base64@@@", "target_type": "owner"})
            self.assertEqual(res.status_code, 400)

    def test_cached_application_owner_is_reused_for_both_endpoints(self):
        owner = SimpleNamespace(id=123, name='owner', display_name='Owner')
        application = SimpleNamespace(owner=owner, team=None)
        recipient = SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(id=456)))
        with patch.dict(os.environ, {'DISCORD_TOKEN': 'synthetic-token'}), \
             patch.object(discord.Client, 'application', new_callable=PropertyMock, return_value=application), \
             patch.object(discord.Client, 'application_info', new_callable=AsyncMock) as fetch_application, \
             patch.object(discord.Client, 'login', new_callable=AsyncMock), \
             patch.object(discord.Client, 'close', new_callable=AsyncMock) as close, \
             patch.object(discord.Client, 'fetch_channel', new_callable=AsyncMock), \
             patch.object(discord.Client, 'fetch_user', new_callable=AsyncMock, return_value=recipient):
            with TestClient(app) as client:
                recipients = client.get('/api/discord/recipients')
                self.assertEqual(recipients.status_code, 200)
                self.assertEqual(recipients.json()['owner']['id'], '123')
                sent = client.post('/api/send-recap', json={
                    'image_base64': 'aW1hZ2U=', 'target_type': 'owner'})
                self.assertEqual(sent.status_code, 200)
                self.assertEqual(sent.json()['message_id'], '456')
        fetch_application.assert_not_awaited()
        self.assertEqual(close.await_count, 2)

    @patch("discord.Client.close", new_callable=AsyncMock)
    @patch("discord.Client.login", new_callable=AsyncMock)
    def test_recipients_closes_client_on_login_failure(self, mock_login, mock_close):
        mock_login.side_effect = RuntimeError("synthetic login failure")
        with patch.dict(os.environ, {"DISCORD_TOKEN": "synthetic-token"}):
            with TestClient(app) as client:
                res = client.get("/api/discord/recipients")
        self.assertEqual(res.status_code, 200)
        self.assertFalse(res.json()["bot_configured"])
        self.assertIsNone(res.json()["owner"])
        mock_close.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
