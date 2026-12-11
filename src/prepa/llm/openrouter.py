"""Bounded OpenRouter adapter. Shared workflows use explicit free models."""

import json
import math
import os
import re
from collections.abc import Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, ClassVar

import httpx

from prepa.agents.contracts import ImageInput

from .errors import LLMError as LLMError  # re-exported for existing imports
from .images import check_images, user_content
from .usage import report_usage

DEFAULT_MODEL = "dots-studio/dots-3-note-preview:free"
EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh")
BASE_URL = "https://openrouter.ai/api/v1"
# Provider slugs and USD per million input/output tokens used in the tutoring experiments.
_SONNET_SUMMARY_MODEL = "anthropic/claude-sonnet-4.6"
_LOW_EFFORT_SUMMARY_MODEL = "openai/gpt-6.1-terra"
_SUMMARY_ROUTES = {
    _LOW_EFFORT_SUMMARY_MODEL: (("google-vertex/global",), 1.0, 5.0),
    "openai/gpt-4.1-mini": (("azure", "openai"), 0.40, 1.60),
    "openai/gpt-4.1": (("azure", "openai"), 2.00, 8.00),
    _SONNET_SUMMARY_MODEL: (("amazon-bedrock/global", "anthropic", "azure/global"), 3.00, 15.00),
}


@dataclass(frozen=True)
class OpenRouterSettings:
    # USD per million tokens, the unit of provider.max_price.
    max_prompt_price: ClassVar[float] = 0
    max_completion_price: ClassVar[float] = 0

    api_key: str = field(repr=False)
    model: str = DEFAULT_MODEL
    timeout_seconds: float = 120
    max_tokens: int = 8192
    reasoning: str = "default"

    def __post_init__(self) -> None:
        if self.reasoning not in ("default", "off"):
            raise ValueError("OPENROUTER_REASONING: default или off")
        if not self.api_key.strip():
            raise ValueError("Задайте OPENROUTER_API_KEY для PREPARATION_MODE=real")
        self._validate_model()
        if not math.isfinite(self.timeout_seconds) or not 1 <= self.timeout_seconds <= 120:
            raise ValueError("OPENROUTER_TIMEOUT_SECONDS: от 1 до 120")
        if type(self.max_tokens) is not int or not 256 <= self.max_tokens <= 16384:
            raise ValueError("OPENROUTER_MAX_TOKENS: от 256 до 16384")

    def _validate_model(self) -> None:
        if not self.model.endswith(":free"):
            raise ValueError("OPENROUTER_MODEL должен быть явной бесплатной моделью (:free)")

    @classmethod
    def from_env(cls) -> "OpenRouterSettings":
        # A fixed official origin prevents accidental forwarding of credentials to a custom URL.
        if os.environ.get("OPENROUTER_BASE_URL", BASE_URL).rstrip("/") != BASE_URL:
            raise ValueError("OPENROUTER_BASE_URL должен указывать на официальный API OpenRouter")
        try:
            timeout = float(os.environ.get("OPENROUTER_TIMEOUT_SECONDS", "120"))
            tokens = int(os.environ.get("OPENROUTER_MAX_TOKENS", "8192"))
        except ValueError:
            raise ValueError("Некорректные лимиты OpenRouter") from None
        return cls(
            api_key=os.environ.get("OPENROUTER_API_KEY", ""),
            model=os.environ.get("OPENROUTER_MODEL", "").strip() or DEFAULT_MODEL,
            timeout_seconds=timeout,
            max_tokens=tokens,
            reasoning=os.environ.get("OPENROUTER_REASONING", "default").strip(),
        )


@dataclass(frozen=True)
class TutoringSummarySettings(OpenRouterSettings):
    """Explicit paid route for the tutoring quote selector alone."""

    max_prompt_price: ClassVar[float] = 1.20
    max_completion_price: ClassVar[float] = 3.00
    max_tokens: int = field(default=256, init=False)
    reasoning: str = field(default="default", init=False)

    def __post_init__(self) -> None:
        if self.model == _LOW_EFFORT_SUMMARY_MODEL:
            object.__setattr__(self, "max_tokens", 1024)
        super().__post_init__()

    def _validate_model(self) -> None:
        if not re.fullmatch(
            r"[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*", self.model
        ) or self.model.startswith("openrouter/"):
            raise ValueError("TUTORING_SUMMARIZER_MODEL требует точный ID отдельной модели")

    @classmethod
    def from_env(cls) -> "TutoringSummarySettings":
        common = OpenRouterSettings.from_env()
        return cls(
            api_key=common.api_key,
            model=os.environ.get("TUTORING_SUMMARIZER_MODEL", "").strip(),
            timeout_seconds=common.timeout_seconds,
        )


@dataclass(frozen=True)
class PaidRouteSettings(OpenRouterSettings):
    """A paid model for one role, capped by price; OpenRouter enforces provider.max_price.

    Prices are USD per million input/output tokens. ``providers`` pins the upstream
    (for example ``("openai",)``) so behaviour matches measurements on that provider.
    """

    prompt_price: float = 0
    completion_price: float = 0
    providers: tuple[str, ...] = ()
    effort: str | None = None
    image_detail: str | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        for price in (self.prompt_price, self.completion_price):
            if not math.isfinite(price) or price <= 0:
                raise ValueError("Платный маршрут OpenRouter: укажите цены больше нуля")
        if self.effort not in (None, *EFFORTS):
            raise ValueError("Рассуждения: " + ", ".join(EFFORTS))
        if self.image_detail not in (None, "low", "high", "auto"):
            raise ValueError("Детализация картинок: low, high или auto")
        if not all(re.fullmatch(r"[a-z0-9][a-z0-9./-]*", p) for p in self.providers):
            raise ValueError("Провайдеры OpenRouter: slug через запятую, например openai")

    def _validate_model(self) -> None:
        if not re.fullmatch(r"[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._:-]*", self.model):
            raise ValueError("Модель OpenRouter: точный ID вида openai/gpt-6.1-terra")


class OpenRouterLLM:
    def __init__(
        self, settings: OpenRouterSettings, *, http: httpx.AsyncClient | None = None
    ) -> None:
        self.settings = settings
        self.http = http or httpx.AsyncClient(timeout=settings.timeout_seconds)

    async def aclose(self) -> None:
        await self.http.aclose()

    async def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        try:
            response = await self.http.request(
                method, BASE_URL + path, timeout=self.settings.timeout_seconds, **kwargs
            )
        except httpx.TimeoutException:
            raise LLMError("timeout") from None
        except httpx.HTTPError:
            raise LLMError("unavailable") from None
        if response.status_code != 200:
            code = {
                400: "invalid_request",
                401: "authentication",
                402: "quota",
                403: "access_denied",
                404: "model_unavailable",
                429: "rate_limit",
                502: "provider_unavailable",
                503: "provider_unavailable",
                504: "provider_unavailable",
            }.get(response.status_code, "unavailable")
            raise LLMError(code)
        if len(response.content) > (5_000_000 if path == "/models" else 1_000_000):
            raise LLMError("response_too_large")
        try:
            value = response.json()
        except ValueError:
            raise LLMError("invalid_response") from None
        if not isinstance(value, dict) or "error" in value:
            raise LLMError("invalid_response")
        return value

    def _provider_options(self) -> dict[str, Any]:
        settings = self.settings
        prices = {"prompt": settings.max_prompt_price, "completion": settings.max_completion_price}
        options: dict[str, Any] = {"require_parameters": True, "max_price": prices}
        if isinstance(settings, PaidRouteSettings):
            prices.update(
                prompt=settings.prompt_price, completion=settings.completion_price, request=0
            )
            options["sort"] = "price"
            if settings.providers:
                options.update(only=list(settings.providers), allow_fallbacks=False)
        elif isinstance(settings, TutoringSummarySettings):
            options.update(allow_fallbacks=False, sort="price")
            prices["request"] = 0
            if route := _SUMMARY_ROUTES.get(settings.model):
                providers, prompt_price, completion_price = route
                options["only"] = list(providers)
                prices.update(prompt=prompt_price, completion=completion_price)
        return options

    async def check_model(self) -> None:
        """Recheck public catalog before each preparation, before sending personal context."""
        catalog = await self._request("GET", "/models")
        for model in catalog.get("data", ()):
            if isinstance(model, dict) and model.get("id") == self.settings.model:
                try:
                    prices = model["pricing"]
                    limits = self._provider_options()["max_price"]
                    affordable = (
                        0
                        <= Decimal(str(prices["prompt"])) * 1_000_000
                        <= Decimal(str(limits["prompt"]))
                        and 0
                        <= Decimal(str(prices["completion"])) * 1_000_000
                        <= Decimal(str(limits["completion"]))
                        and Decimal(str(prices.get("request", "0"))) == 0
                    )
                except (KeyError, TypeError, InvalidOperation):
                    affordable = False
                supported = model.get("supported_parameters", ())
                if not affordable:
                    raise LLMError(
                        "summary_price_limit"
                        if isinstance(self.settings, TutoringSummarySettings)
                        else "price_limit"
                        if isinstance(self.settings, PaidRouteSettings)
                        else "model_not_free"
                    )
                if not {"response_format", "structured_outputs"} <= set(supported):
                    raise LLMError("structured_outputs_unavailable")
                if self.settings.reasoning == "off" and (
                    "reasoning" not in supported
                    or model.get("reasoning", {}).get("mandatory", False)
                ):
                    raise LLMError("reasoning_configuration_unavailable")
                return
        raise LLMError("model_unavailable")

    async def generate(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        response_schema: dict[str, Any],
        images: Sequence[ImageInput] = (),
    ) -> dict[str, Any]:
        paid_summary = isinstance(self.settings, TutoringSummarySettings)
        low_effort = paid_summary and self.settings.model == _LOW_EFFORT_SUMMARY_MODEL
        native_schema = response_schema
        if (
            paid_summary
            and (low_effort or self.settings.model == _SONNET_SUMMARY_MODEL)
            and response_schema.get("title") == "QuoteSelection"
        ):
            # These endpoints accept an integer array. QuoteSelection enforces all ID constraints.
            native_schema = deepcopy(response_schema)
            selected = native_schema["properties"]["selected"]
            selected.pop("maxItems", None)
            selected.pop("uniqueItems", None)
            selected["items"].pop("minimum", None)
        # The low-effort profile used the portable schema in both places in the measured requests.
        schema_text = json.dumps(
            native_schema if low_effort else response_schema, ensure_ascii=False
        )
        instruction = (
            system_prompt
            + "\nТочная JSON Schema результата (объект без Markdown и обёрток):\n"
            + schema_text
        )
        if len(instruction) + len(user_prompt) > 300_000:
            raise LLMError("input_too_large")
        check_images(images)
        if paid_summary:
            await self.check_model()
        sampling: dict[str, Any] = {"temperature": 0.2}
        routed = self.settings if isinstance(self.settings, PaidRouteSettings) else None
        if routed:
            # Reasoning models take no temperature; the effort is the only sampling knob.
            sampling = {"reasoning": {"effort": routed.effort}} if routed.effort else {}
        elif low_effort:
            sampling = {"reasoning": {"effort": "low"}}
        elif self.settings.reasoning == "off":
            sampling["reasoning"] = {"enabled": False}
        result = await self._request(
            "POST",
            "/chat/completions",
            headers={"Authorization": f"Bearer {self.settings.api_key}"},
            json={
                "model": self.settings.model,
                "messages": [
                    {"role": "system", "content": instruction},
                    {
                        "role": "user",
                        "content": user_content(
                            user_prompt, images, routed.image_detail if routed else None
                        ),
                    },
                ],
                "max_tokens": self.settings.max_tokens,
                **sampling,
                "provider": self._provider_options(),
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {
                        "name": response_schema.get("title", "PrepaResponse"),
                        # Existing schemas contain unions/defaults. Local Pydantic validation
                        # remains mandatory; don't rewrite the shared schema to fit strict mode.
                        "strict": False,
                        "schema": native_schema,
                    },
                },
            },
        )
        usage = result.get("usage")
        if isinstance(usage, dict):
            report_usage(
                input_tokens=usage.get("prompt_tokens"),
                output_tokens=usage.get("completion_tokens"),
                cost_usd=usage.get("cost"),
            )
        try:
            choice = result["choices"][0]
            if choice["finish_reason"] != "stop":
                raise LLMError("incomplete_response", finish_reason=choice["finish_reason"])
            content = choice["message"]["content"]
            if not isinstance(content, str) or len(content) > 200_000:
                raise LLMError("invalid_response")
            value = json.loads(content)
            if not isinstance(value, dict):
                raise LLMError("invalid_response")
            return value
        except (KeyError, IndexError, TypeError, ValueError):
            raise LLMError("invalid_response") from None
