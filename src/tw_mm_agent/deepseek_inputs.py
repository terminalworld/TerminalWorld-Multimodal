"""Turn a bridge observation into DeepSeek Harness SDK prompt blocks.

The Harness SDK takes a prompt as a list of content blocks; an image is
carried inline as base64 with its MIME type under the camel-case key the
SDK protocol defines (``SdkEncodedImageBlock``). That is the same
observation the Codex, Claude Code and Antigravity runtimes deliver; only
the wire shape of a block differs, so this module is the DeepSeek
counterpart of :mod:`tw_mm_agent.antigravity_inputs`.
"""

from __future__ import annotations

import base64
import mimetypes
from typing import Any

from tw_mm_agent.bridge import BridgeObservation, ImageAttachment


# The MIME types the SDK image block admits, verbatim from its protocol.
SUPPORTED_IMAGE_MIME_TYPES = {
    "image/gif",
    "image/jpeg",
    "image/png",
    "image/webp",
}


def _mime_type(attachment: ImageAttachment) -> str:
    mime_type, _ = mimetypes.guess_type(attachment.path.name)
    if mime_type == "image/jpg":
        mime_type = "image/jpeg"
    if mime_type not in SUPPORTED_IMAGE_MIME_TYPES:
        raise ValueError(
            f"Unsupported DeepSeek image type for {attachment.path}: {mime_type}"
        )
    return mime_type


def text_block(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def image_block(attachment: ImageAttachment) -> dict[str, Any]:
    return {
        "type": "image",
        "mimeType": _mime_type(attachment),
        "data": base64.b64encode(attachment.path.read_bytes()).decode("ascii"),
    }


def observation_content(
    prompt: str,
    observation: BridgeObservation,
) -> list[dict[str, Any]]:
    """Build the content blocks for one tool result.

    Each image is preceded by its label so an ordered video frame stays
    identifiable after the blocks are flattened into one turn.
    """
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
        content.append(text_block(label))
        content.append(image_block(attachment))
    content.append(text_block(prompt))
    return content
