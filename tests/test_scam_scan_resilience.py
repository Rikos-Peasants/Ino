"""A scam scan can not stall in silence.

A compromised account posted four images, the last a known scam image, into
four channels, and the bot neither acted nor logged anything. The blocklist
is now checked for every image before any burst bookkeeping, every slow step
is bounded and logged, and images added by an edit are scanned too.
"""

import asyncio
import io
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import Config
from controllers.events import EventsController
from controllers.scam_image_controller import ScamImageController
from models.scam_image_manager import ScamImageManager, ScamImageMatch


def png_bytes(color) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (32, 32), color).save(buffer, format="PNG")
    return buffer.getvalue()


INNOCENT = [png_bytes((i * 60, 10, 10)) for i in range(3)]
KNOWN_SCAM = png_bytes((5, 5, 250))


class Attachment:
    def __init__(self, attachment_id, body, filename="image.png"):
        self.id = attachment_id
        self.filename = filename
        self.body = body
        self.size = len(body)
        self.width = self.height = 32
        self.content_type = "image/png"
        self.url = f"https://cdn.discordapp.com/attachments/1/{attachment_id}/{filename}"

    async def read(self, use_cached=False):
        return self.body


class Message:
    def __init__(self, attachments, channel_id=100, message_id=10):
        self.id = message_id
        self.channel = SimpleNamespace(id=channel_id, name="general", mention=f"<#{channel_id}>")
        self.guild = SimpleNamespace(id=Config.GUILD_ID, name="Guild", get_channel=lambda _id: None)
        self.author = SimpleNamespace(id=42, bot=False, mention="<@42>", send=AsyncMock())
        self.attachments = attachments
        self.content = ""
        self.jump_url = "https://discord.com/channels/1/2/3"
        self.deleted = False

    async def delete(self):
        self.deleted = True


def _controller(find_match):
    manager = ScamImageManager.__new__(ScamImageManager)
    manager.find_match = find_match
    manager.record_detection = lambda *_args, **_kwargs: "detection"
    manager.update_detection_delete_result = lambda *_args, **_kwargs: None
    bot = SimpleNamespace(is_owner=AsyncMock(return_value=False), leaderboard_manager=None)
    controller = ScamImageController(bot, manager)
    controller.enabled = True
    controller.delete_matches = True
    controller._send_detection_log = AsyncMock()
    controller._maybe_send_cross_channel_alert = AsyncMock()
    controller._build_alert_image_file = AsyncMock(return_value=(None, None))
    return controller


def _blocklist(_filename, body, _distance):
    if body == KNOWN_SCAM:
        return ScamImageMatch(kind="dhash", label="known scam", detail="distance=0")
    return None


async def _forever(*_args, **_kwargs):
    await asyncio.Event().wait()


def _spam_message():
    bodies = INNOCENT + [KNOWN_SCAM]
    return Message([Attachment(i, body) for i, body in enumerate(bodies)])


class ScanOrderTests(unittest.TestCase):
    def test_known_scam_image_last_in_message_is_acted_on_first(self):
        controller = _controller(_blocklist)
        # Even a burst check that never returns can not hold it up now.
        controller._maybe_send_repeated_image_burst_alert = _forever
        message = _spam_message()

        result = asyncio.run(asyncio.wait_for(controller.scan_message(message), 5))

        self.assertTrue(result)
        self.assertTrue(message.deleted)
        controller._send_detection_log.assert_awaited_once()

    def test_clean_images_still_feed_the_burst_check(self):
        controller = _controller(_blocklist)
        controller._maybe_send_repeated_image_burst_alert = AsyncMock()
        message = Message([Attachment(i, body) for i, body in enumerate(INNOCENT)])

        self.assertFalse(asyncio.run(controller.scan_message(message)))
        self.assertEqual(controller._maybe_send_repeated_image_burst_alert.await_count, 3)

    def test_scan_is_logged(self):
        controller = _controller(_blocklist)
        controller._maybe_send_repeated_image_burst_alert = AsyncMock()
        with self.assertLogs("controllers.scam_image_controller", level="INFO") as logs:
            asyncio.run(controller.scan_message(Message([Attachment(1, INNOCENT[0])])))
        self.assertTrue(any("Scam scan: 1 image(s)" in line for line in logs.output))


class TimeoutTests(unittest.TestCase):
    def test_stalled_download_is_logged_and_skipped(self):
        controller = _controller(_blocklist)
        controller.scan_step_timeout_seconds = 0.05
        controller._maybe_send_repeated_image_burst_alert = AsyncMock()
        stuck = Attachment(1, INNOCENT[0])
        stuck.read = _forever
        message = Message([stuck, Attachment(2, KNOWN_SCAM)])

        with self.assertLogs("controllers.scam_image_controller", level="WARNING") as logs:
            result = asyncio.run(asyncio.wait_for(controller.scan_message(message), 5))

        self.assertTrue(result, "the readable scam image after it is still caught")
        self.assertTrue(any("could not read" in line for line in logs.output))

    def test_stalled_burst_check_is_logged(self):
        controller = _controller(_blocklist)
        controller.burst_check_timeout_seconds = 0.05
        controller._maybe_send_repeated_image_burst_alert = _forever

        with self.assertLogs("controllers.scam_image_controller", level="ERROR") as logs:
            result = asyncio.run(
                asyncio.wait_for(controller.scan_message(Message([Attachment(1, INNOCENT[0])])), 5)
            )

        self.assertFalse(result)
        self.assertTrue(any("burst check" in line and "timed out" in line for line in logs.output))


class EditScanTests(unittest.TestCase):
    def _events(self):
        events = EventsController.__new__(EventsController)
        events.bot = SimpleNamespace()
        events._handle_scam_image_detection = AsyncMock(return_value=False)
        return events

    def test_images_added_by_edit_are_scanned(self):
        events = self._events()
        before = Message([])
        after = Message([Attachment(1, KNOWN_SCAM)])
        asyncio.run(events._handle_message_edit(before, after))
        events._handle_scam_image_detection.assert_awaited_once_with(after)

    def test_text_only_edit_is_not_rescanned(self):
        events = self._events()
        attachment = Attachment(1, INNOCENT[0])
        asyncio.run(events._handle_message_edit(Message([attachment]), Message([attachment])))
        events._handle_scam_image_detection.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
