"""Forwarded messages are scanned like uploads.

A forward carries its images in ``message_snapshots`` and leaves
``message.attachments`` empty, so scam detection, the repeated-image burst
check and the NSFW spoiler rule all used to wave forwarded images through
without logging anything.
"""

import asyncio
import io
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from controllers import events as events_module
from controllers.events import EventsController
from controllers.scam_image_controller import ScamImageController
from models.message_media import message_attachments
from models.scam_image_manager import ScamImageManager, ScamImageMatch


def png_bytes(color) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (64, 64), color).save(buffer, format="PNG")
    return buffer.getvalue()


SPAM_IMAGE = png_bytes((10, 200, 30))


class Attachment:
    def __init__(self, attachment_id, filename="image.png", body=SPAM_IMAGE):
        self.id = attachment_id
        self.filename = filename
        self.body = body
        self.size = len(body)
        self.width = 64
        self.height = 64
        self.content_type = "image/png"
        self.url = f"https://cdn.discordapp.com/attachments/1/{attachment_id}/{filename}"

    async def read(self, use_cached=False):
        return self.body

    def is_spoiler(self):
        return self.filename.startswith("SPOILER_")


class Author:
    id = 42
    bot = False
    mention = "<@42>"

    def __init__(self):
        self.dms = []

    async def send(self, *args, **kwargs):
        self.dms.append(args)

    def __str__(self):
        return "spammer"


class ForwardedMessage:
    """A forward: no attachments of its own, the images live in the snapshot."""

    def __init__(self, message_id, channel_id, attachments, *, nsfw=False, author=None):
        self.id = message_id
        self.channel = SimpleNamespace(
            id=channel_id, name=f"chan-{channel_id}", mention=f"<#{channel_id}>", is_nsfw=lambda: nsfw
        )
        self.guild = SimpleNamespace(id=1, name="Guild", get_channel=lambda _id: None)
        self.author = author or Author()
        self.content = ""
        self.jump_url = f"https://discord.com/channels/1/{channel_id}/{message_id}"
        self.attachments = []
        self.message_snapshots = [SimpleNamespace(attachments=attachments, content="")]
        self.deleted = False

    async def delete(self):
        self.deleted = True


def run(coro):
    return asyncio.run(coro)


class MessageAttachmentsTests(unittest.TestCase):
    def test_includes_forwarded_attachments_after_own(self):
        own, forwarded = Attachment(1), Attachment(2)
        message = ForwardedMessage(10, 100, [forwarded])
        message.attachments = [own]
        self.assertEqual(message_attachments(message), [own, forwarded])

    def test_plain_message_without_snapshots(self):
        own = Attachment(1)
        message = SimpleNamespace(attachments=[own])
        self.assertEqual(message_attachments(message), [own])


class _NoSignatures:
    def find_one(self, *_args, **_kwargs):
        return None

    def find(self, *_args, **_kwargs):
        return SimpleNamespace(limit=lambda _n: [])


def _manager():
    manager = ScamImageManager.__new__(ScamImageManager)
    manager.signatures_collection = _NoSignatures()
    return manager


def _controller(manager):
    bot = SimpleNamespace(is_owner=AsyncMock(return_value=False), leaderboard_manager=None)
    controller = ScamImageController(bot, manager)
    controller.enabled = True
    controller.delete_matches = True
    controller.image_burst_ignored_channel_ids = set()
    return controller


class ScamScanTests(unittest.TestCase):
    def test_known_scam_image_in_a_forward_is_deleted(self):
        manager = _manager()
        manager.find_match = lambda *_args: ScamImageMatch(kind="sha256", label="scam", detail="x")
        manager.record_detection = lambda *_args, **_kwargs: "detection"
        manager.update_detection_delete_result = lambda *_args, **_kwargs: None
        controller = _controller(manager)
        controller._send_detection_log = AsyncMock()
        controller._maybe_send_cross_channel_alert = AsyncMock()

        message = ForwardedMessage(10, 100, [Attachment(1)])
        self.assertTrue(run(controller.scan_message(message)))
        self.assertTrue(message.deleted)
        controller._send_detection_log.assert_awaited_once()

    def test_forwarded_burst_across_three_channels_is_caught(self):
        controller = _controller(_manager())
        controller._send_image_burst_alert = AsyncMock()
        author = Author()
        # The same original forwarded three times keeps its attachment id.
        messages = [
            ForwardedMessage(10 + i, channel_id, [Attachment(7)], author=author)
            for i, channel_id in enumerate([101, 102, 103])
        ]

        async def scan_all():
            for message in messages:
                await controller.scan_message(message)

        run(scan_all())
        self.assertTrue(all(message.deleted for message in messages))
        controller._send_image_burst_alert.assert_awaited_once()

    def test_alert_copies_forwarded_images(self):
        controller = _controller(_manager())
        seen = []

        async def build_one(candidate, body=None, *, index=0):
            seen.append(candidate.id)
            return None, None

        controller._build_alert_image_file = build_one
        first, second = Attachment(1), Attachment(2)
        message = ForwardedMessage(10, 100, [first, second])
        run(controller._build_alert_image_files(message, first, SPAM_IMAGE))
        self.assertEqual(seen, [1, 2])


class NsfwSpoilerTests(unittest.TestCase):
    def _check(self, message):
        controller = EventsController.__new__(EventsController)
        controller.bot = SimpleNamespace()
        with patch.object(events_module, "should_dm", AsyncMock(return_value=False)):
            run(controller._check_nsfw_spoiler(message))

    def test_unspoilered_forward_in_nsfw_channel_is_deleted(self):
        message = ForwardedMessage(10, 100, [Attachment(1, "pic.png")], nsfw=True)
        self._check(message)
        self.assertTrue(message.deleted)

    def test_spoilered_forward_is_kept(self):
        message = ForwardedMessage(10, 100, [Attachment(1, "SPOILER_pic.png")], nsfw=True)
        self._check(message)
        self.assertFalse(message.deleted)

    def test_forward_outside_nsfw_is_kept(self):
        message = ForwardedMessage(10, 100, [Attachment(1, "pic.png")], nsfw=False)
        self._check(message)
        self.assertFalse(message.deleted)


if __name__ == "__main__":
    unittest.main()
