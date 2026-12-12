"""Images in chat requests: limits shared by every adapter and the OpenAI-style message."""

import base64
from collections.abc import Sequence
from typing import Any

from prepa.agents.contracts import ImageInput

from .errors import LLMError

MAX_IMAGES = 10  # one homework submission holds up to 10 attachments
MAX_IMAGE_BYTES = 8_000_000
MEDIA_TYPES = {"image/png", "image/jpeg", "image/webp"}


def check_images(images: Sequence[ImageInput]) -> None:
    """Reject before any request: too many, too large, empty or of an unsupported type."""

    if len(images) > MAX_IMAGES:
        raise LLMError("too_many_images")
    for image in images:
        if image.media_type not in MEDIA_TYPES or not image.data:
            raise LLMError("invalid_image")
        if len(image.data) > MAX_IMAGE_BYTES:
            raise LLMError("image_too_large")


def encoded(image: ImageInput) -> str:
    return base64.b64encode(image.data).decode("ascii")


def user_content(
    text: str, images: Sequence[ImageInput], detail: str | None = None
) -> str | list[dict[str, Any]]:
    """Plain string without images keeps the existing wire format unchanged."""

    if not images:
        return text
    parts: list[dict[str, Any]] = [{"type": "text", "text": text}]
    for image in images:
        url: dict[str, Any] = {"url": f"data:{image.media_type};base64,{encoded(image)}"}
        if detail:
            url["detail"] = detail
        parts.append({"type": "image_url", "image_url": url})
    return parts
