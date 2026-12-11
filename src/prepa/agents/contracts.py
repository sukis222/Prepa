"""Small provider boundary; the shared llm/ client supplies this implementation."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

ImageType = Literal["image/png", "image/jpeg", "image/webp"]


class StructuredLLM(Protocol):
    async def generate(
        self, *, system_prompt: str, user_prompt: str, response_schema: dict[str, Any]
    ) -> str | dict[str, Any]:
        """Return a JSON object or JSON string; never Markdown or a document template.

        The adapter handles credentials, model selection and provider errors. Pass the
        supplied JSON Schema as the provider's response format when supported.
        """
        ...


@dataclass(frozen=True)
class ImageInput:
    """One picture sent with the user prompt, e.g. a photo of a pupil's solution."""

    media_type: ImageType
    data: bytes = field(repr=False)


class VisionLLM(Protocol):
    async def generate(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        response_schema: dict[str, Any],
        images: Sequence[ImageInput] = (),
    ) -> str | dict[str, Any]:
        """Same contract as StructuredLLM; images follow the user prompt in order."""
        ...
