from __future__ import annotations

import base64
import mimetypes
from collections.abc import AsyncIterator
from typing import Any

from tw_mm_agent.bridge import BridgeObservation, ImageAttachment


SUPPORTED_IMAGE_MEDIA_TYPES = {
    "image/gif",
    "image/jpeg",
    "image/png",
    "image/webp",
}


def _media_type(attachment: ImageAttachment) -> str:
    media_type, _ = mimetypes.guess_type(attachment.path.name)
    if media_type == "image/jpg":
        media_type = "image/jpeg"
    if media_type not in SUPPORTED_IMAGE_MEDIA_TYPES:
        raise ValueError(
            f"Unsupported Claude image type for {attachment.path}: {media_type}"
        )
    return media_type


def image_content_block(attachment: ImageAttachment) -> dict[str, Any]:
    return {
        "type": "image",
        "source": {
            "type": "base64",
            "media_type": _media_type(attachment),
            "data": base64.b64encode(attachment.path.read_bytes()).decode("ascii"),
        },
    }


def observation_content(
    prompt: str,
    observation: BridgeObservation,
) -> list[dict[str, Any]]:
    content: list[dict[str, Any]] = []
    for attachment in observation.image_attachments:
        if attachment.timestamp_seconds is None:
            label = f"Image observation {attachment.label}."
        else:
            source_time = attachment.source_timestamp_seconds
            source_note = (
                f", source t={source_time:.6f}s"
                if source_time is not None
                else ""
            )
            label = (
                f"Ordered video frame {attachment.label}: "
                f"clip t={attachment.timestamp_seconds:.6f}s{source_note}."
            )
        content.append({"type": "text", "text": label})
        content.append(image_content_block(attachment))
    content.append({"type": "text", "text": prompt})
    return content


async def user_message_stream(
    content: list[dict[str, Any]],
) -> AsyncIterator[dict[str, Any]]:
    yield {
        "type": "user",
        "message": {
            "role": "user",
            "content": content,
        },
        "parent_tool_use_id": None,
    }
