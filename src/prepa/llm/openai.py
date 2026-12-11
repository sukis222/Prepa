"""Direct OpenAI Chat Completions adapter with structured output and image input."""

import json
import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

import httpx

from prepa.agents.contracts import ImageInput

from .errors import LLMError
from .images import check_images, user_content
from .usage import report_usage

BASE_URL = "https://api.openai.com/v1"
# Models accept different subsets: gpt-5.4 takes none..xhigh, older ones minimal..high.
Effort = Literal["none", "minimal", "low", "medium", "high", "xhigh"]
Detail = Literal["low", "high", "auto"]


def _error(code: str, finish_reason: object = None) -> LLMError:
    return LLMError(code, finish_reason=finish_reason, provider="OpenAI")


@dataclass(frozen=True)
class OpenAISettings:
    """Prices are USD per million tokens; without them a call's cost stays unknown."""

    api_key: str = field(repr=False)
    model: str
    timeout_seconds: float = 120
    max_output_tokens: int = 4096
    reasoning_effort: Effort | None = None
    image_detail: Detail = "high"
    input_price: float | None = None
    output_price: float | None = None

    def __post_init__(self) -> None:
        if not self.api_key.strip():
            raise ValueError("Задайте OPENAI_API_KEY")
        if not self.model.strip() or any(c.isspace() for c in self.model):
            raise ValueError("Модель OpenAI: требуется точный ID")
        if not math.isfinite(self.timeout_seconds) or not 1 <= self.timeout_seconds <= 300:
            raise ValueError("Таймаут OpenAI: от 1 до 300 секунд")
        if type(self.max_output_tokens) is not int or not 64 <= self.max_output_tokens <= 32768:
            raise ValueError("Лимит ответа OpenAI: от 64 до 32768 токенов")
        for price in (self.input_price, self.output_price):
            if price is not None and (not math.isfinite(price) or price < 0):
                raise ValueError("Цена OpenAI: неотрицательное число за миллион токенов")

    def cost(self, input_tokens: object, output_tokens: object) -> float | None:
        if self.input_price is None or self.output_price is None:
            return None
        if type(input_tokens) is not int or type(output_tokens) is not int:
            return None
        return (input_tokens * self.input_price + output_tokens * self.output_price) / 1e6


class OpenAILLM:
    def __init__(self, settings: OpenAISettings, *, http: httpx.AsyncClient | None = None) -> None:
        self.settings = settings
        self.http = http or httpx.AsyncClient(timeout=settings.timeout_seconds)

    async def aclose(self) -> None:
        await self.http.aclose()

    async def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        try:
            response = await self.http.request(
                method,
                BASE_URL + path,
                headers={"Authorization": f"Bearer {self.settings.api_key}"},
                timeout=self.settings.timeout_seconds,
                **kwargs,
            )
        except httpx.TimeoutException:
            raise _error("timeout") from None
        except httpx.HTTPError:
            raise _error("unavailable") from None
        if response.status_code != 200:
            raise _error(
                {
                    400: "invalid_request",
                    401: "authentication",
                    403: "access_denied",
                    404: "model_unavailable",
                    429: "rate_limit",
                    500: "provider_unavailable",
                    502: "provider_unavailable",
                    503: "provider_unavailable",
                    504: "provider_unavailable",
                }.get(response.status_code, "unavailable")
            )
        if len(response.content) > 1_000_000:
            raise _error("response_too_large")
        try:
            value = response.json()
        except ValueError:
            raise _error("invalid_response") from None
        if not isinstance(value, dict) or "error" in value:
            raise _error("invalid_response")
        return value

    async def check_model(self) -> None:
        """The key can see the model; sends no prompt and costs nothing."""
        await self._request("GET", f"/models/{self.settings.model}")

    async def generate(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        response_schema: dict[str, Any],
        images: Sequence[ImageInput] = (),
    ) -> dict[str, Any]:
        settings = self.settings
        instruction = (
            system_prompt
            + "\nТочная JSON Schema результата (объект без Markdown и обёрток):\n"
            + json.dumps(response_schema, ensure_ascii=False)
        )
        if len(instruction) + len(user_prompt) > 300_000:
            raise _error("input_too_large")
        check_images(images)
        content = user_content(user_prompt, images)
        if isinstance(content, list):
            for part in content:
                if part["type"] == "image_url":
                    part["image_url"]["detail"] = settings.image_detail
        body: dict[str, Any] = {
            "model": settings.model,
            "messages": [
                {"role": "system", "content": instruction},
                {"role": "user", "content": content},
            ],
            "max_completion_tokens": settings.max_output_tokens,
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": response_schema.get("title", "PrepaResponse"),
                    # Shared schemas use unions/defaults; local Pydantic validation stays mandatory.
                    "strict": False,
                    "schema": response_schema,
                },
            },
        }
        if settings.reasoning_effort is not None:
            body["reasoning_effort"] = settings.reasoning_effort
        result = await self._request("POST", "/chat/completions", json=body)
        usage = result.get("usage")
        if isinstance(usage, dict):
            report_usage(
                input_tokens=usage.get("prompt_tokens"),
                output_tokens=usage.get("completion_tokens"),
                cost_usd=settings.cost(usage.get("prompt_tokens"), usage.get("completion_tokens")),
            )
        try:
            choice = result["choices"][0]
            if choice["finish_reason"] != "stop":
                raise _error("incomplete_response", choice["finish_reason"])
            message = choice["message"]
            if message.get("refusal"):
                raise _error("refused")
            text = message["content"]
            if not isinstance(text, str) or len(text) > 200_000:
                raise _error("invalid_response")
            value = json.loads(text)
            if not isinstance(value, dict):
                raise _error("invalid_response")
            return value
        except (KeyError, IndexError, TypeError, ValueError):
            raise _error("invalid_response") from None
