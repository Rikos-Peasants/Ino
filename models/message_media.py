"""Attachments a message actually shows, forwards included."""

from typing import Any, List


def message_attachments(message: Any) -> List[Any]:
    """Every attachment on ``message``, plus those inside forwarded messages.

    A forward keeps its images in ``message.message_snapshots`` and leaves
    ``message.attachments`` empty, so anything that only looked at the latter
    let forwarded images through without a scan.
    """
    attachments = list(getattr(message, "attachments", None) or [])
    for snapshot in getattr(message, "message_snapshots", None) or []:
        attachments.extend(getattr(snapshot, "attachments", None) or [])
    return attachments
