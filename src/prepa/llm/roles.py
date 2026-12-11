"""The only place that decides which model serves which job.

Application code asks ModelRegistry for a role and gets a metered client or None when
the role is switched off. Adapters with identical settings are shared, created on first
use and closed together. Configuration comes from the environment; the earlier
variables keep their meaning.
"""

import logging
import os
from collections.abc import Callable
from enum import StrEnum
from typing import Any

from .fallback import RateLimitFallbackLLM
from .ollama import OllamaLLM, OllamaSettings
from .openai import OpenAILLM, OpenAISettings
from .openrouter import (
    OpenRouterLLM,
    OpenRouterSettings,
    PaidRouteSettings,
    TutoringSummarySettings,
)
from .usage import Adapter, MeteredLLM, UsageBook

logger = logging.getLogger(__name__)


class Role(StrEnum):
    PREPARATION = "preparation"
    """Legacy bot: free-form request reading, source task selection, lesson summary."""
    TUTORING_ROUTER = "tutoring_router"
    """Tutoring bot: intent classification of free text (TUTORING_ROUTER=llm)."""
    TUTORING_SUMMARY = "tutoring_summary"
    """Tutoring bot: quote selection for confirmed lesson summaries."""
    HOMEWORK_CHECK = "homework_check"
    """Checking a pupil's photographed solution; needs image input."""
    HINT = "hint"
    """One guiding hint for a pupil stuck on an assigned task; never the answer."""


def _get(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _float(name: str) -> float | None:
    raw = _get(name)
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        raise ValueError(f"{name}: число") from None


class ModelRegistry:
    def __init__(self) -> None:
        self.usage = UsageBook()
        self._adapters: dict[tuple[str, Any], Adapter] = {}
        self._roles: dict[Role, MeteredLLM | None] = {}

    async def __aenter__(self) -> "ModelRegistry":
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    def get(self, role: Role) -> MeteredLLM | None:
        """Client for the role, or None when the configuration leaves the role without a model."""
        if role not in self._roles:
            self._roles[role] = self._build(role)
        return self._roles[role]

    def require(self, role: Role) -> MeteredLLM:
        llm = self.get(role)
        if llm is None:
            raise ValueError(f"Для роли {role} модель не настроена")
        return llm

    async def aclose(self) -> None:
        adapters, self._adapters = list(self._adapters.values()), {}
        self._roles = {}
        errors = []
        for adapter in adapters:
            try:
                await adapter.aclose()
            except Exception as error:  # close everything before reporting
                errors.append(error)
        if errors:
            raise errors[0]

    # Building -----------------------------------------------------------------

    def _shared(self, key: tuple[str, Any], create: Callable[[], Adapter]) -> Adapter:
        if key not in self._adapters:
            self._adapters[key] = create()
        return self._adapters[key]

    def _metered(self, role: Role, adapter: Adapter, provider: str, model: str) -> MeteredLLM:
        return MeteredLLM(
            adapter, role=role, provider=provider, model=model, totals=self.usage.for_role(role)
        )

    def _openrouter(self, settings: OpenRouterSettings) -> Adapter:
        return self._shared(("openrouter", settings), lambda: OpenRouterLLM(settings))

    def _ollama(self, settings: OllamaSettings) -> Adapter:
        return self._shared(("ollama", settings), lambda: OllamaLLM(settings))

    def _build(self, role: Role) -> MeteredLLM | None:
        builders: dict[Role, Callable[[], MeteredLLM | None]] = {
            Role.PREPARATION: self._preparation,
            Role.TUTORING_ROUTER: self._tutoring_router,
            Role.TUTORING_SUMMARY: self._tutoring_summary,
            Role.HOMEWORK_CHECK: lambda: self._direct(Role.HOMEWORK_CHECK, "HOMEWORK_CHECK", 16000),
            Role.HINT: lambda: self._direct(Role.HINT, "HINT", 4000),
        }
        return builders[role]()

    def _preparation(self) -> MeteredLLM:
        provider = _get("LLM_PROVIDER", "openrouter").lower()
        if provider not in ("openrouter", "ollama", "auto", "openai"):
            raise ValueError("LLM_PROVIDER должен быть openrouter, ollama, auto или openai")
        if provider == "openai":
            return self._require(self._direct(Role.PREPARATION, "LLM", 8192, "openai"), "LLM")
        if provider == "ollama":
            local = OllamaSettings.from_env()
            return self._metered(Role.PREPARATION, self._ollama(local), "ollama", local.model)
        remote = OpenRouterSettings.from_env()
        if provider == "openrouter":
            adapter = self._openrouter(remote)
            return self._metered(Role.PREPARATION, adapter, "openrouter", remote.model)
        local = OllamaSettings.from_env()
        adapter = self._shared(
            ("auto", (remote, local)),
            lambda: RateLimitFallbackLLM(OpenRouterLLM(remote), OllamaLLM(local)),
        )
        return self._metered(Role.PREPARATION, adapter, "openrouter+ollama", remote.model)

    def _tutoring_router(self) -> MeteredLLM:
        provider = _get("TUTORING_ROUTER_PROVIDER", "openrouter").lower()
        if provider != "openrouter" or _get("TUTORING_ROUTER_MODEL"):
            llm = self._direct(Role.TUTORING_ROUTER, "TUTORING_ROUTER", 1024, provider)
            return self._require(llm, "TUTORING_ROUTER")
        # Default: the shared free OpenRouter model, as before.
        settings = OpenRouterSettings.from_env()
        adapter = self._openrouter(settings)
        return self._metered(Role.TUTORING_ROUTER, adapter, "openrouter", settings.model)

    def _tutoring_summary(self) -> MeteredLLM | None:
        mode = _get("TUTORING_SUMMARIZER", "local")
        if mode in ("openai", "ollama"):
            try:
                llm = self._direct(Role.TUTORING_SUMMARY, "TUTORING_SUMMARIZER", 1024, mode)
                return self._require(llm, "TUTORING_SUMMARIZER")
            except ValueError:
                logger.warning("Invalid summary model configuration; using local quote selection")
                return None
        if mode != "openrouter":
            return None
        if not _get("TUTORING_SUMMARIZER_MODEL"):
            # Without a dedicated model the summary shares the free tutoring model.
            settings = OpenRouterSettings.from_env()
            adapter = self._openrouter(settings)
            return self._metered(Role.TUTORING_SUMMARY, adapter, "openrouter", settings.model)
        try:
            paid = TutoringSummarySettings.from_env()
        except ValueError:
            logger.warning("Invalid dedicated summary configuration; using local quote selection")
            return None
        adapter = self._shared(("openrouter", paid), lambda: OpenRouterLLM(paid))
        return self._metered(Role.TUTORING_SUMMARY, adapter, "openrouter", paid.model)

    @staticmethod
    def _require(llm: MeteredLLM | None, prefix: str) -> MeteredLLM:
        if llm is None:
            raise ValueError(f"{prefix}_MODEL: укажите модель")
        return llm

    def _direct(
        self, role: Role, prefix: str, max_tokens: int, provider: str | None = None
    ) -> MeteredLLM | None:
        """A role configured by PREFIX_* variables on OpenAI, a paid OpenRouter route or Ollama.

        PREFIX_PROVIDER picks the provider unless the caller fixes it; an empty
        PREFIX_MODEL switches the role off.
        """
        model = _get(f"{prefix}_MODEL")
        if not model:
            return None
        provider = (provider or _get(f"{prefix}_PROVIDER", "openai")).lower()
        if provider == "ollama":
            local = OllamaSettings(model=model)
            return self._metered(role, self._ollama(local), "ollama", model)
        if provider not in ("openai", "openrouter"):
            raise ValueError(f"{prefix}_PROVIDER: openai, openrouter или ollama")
        effort = _get(f"{prefix}_REASONING") or None
        detail = _get(f"{prefix}_IMAGE_DETAIL", "high")
        tokens = _get(f"{prefix}_MAX_TOKENS", str(max_tokens))
        if effort not in (None, "minimal", "low", "medium", "high"):
            raise ValueError(f"{prefix}_REASONING: minimal, low, medium или high")
        if detail not in ("low", "high", "auto"):
            raise ValueError(f"{prefix}_IMAGE_DETAIL: low, high или auto")
        if not tokens.isdigit():
            raise ValueError(f"{prefix}_MAX_TOKENS: целое число")
        prices = _float(f"{prefix}_INPUT_PRICE"), _float(f"{prefix}_OUTPUT_PRICE")
        adapter: Adapter
        if provider == "openrouter":
            if prices[0] is None or prices[1] is None:
                raise ValueError(
                    f"{prefix}_INPUT_PRICE и {prefix}_OUTPUT_PRICE обязательны для openrouter: "
                    "это потолок цены за миллион токенов"
                )
            route = PaidRouteSettings(
                api_key=_get("OPENROUTER_API_KEY"),
                model=model,
                max_tokens=int(tokens),
                prompt_price=prices[0],
                completion_price=prices[1],
                providers=tuple(
                    p.strip()
                    for p in _get(f"{prefix}_OPENROUTER_PROVIDERS").split(",")
                    if p.strip()
                ),
                effort=effort,
                image_detail=detail,
            )
            adapter = self._shared(("openrouter", route), lambda: OpenRouterLLM(route))
            return self._metered(role, adapter, "openrouter", model)
        settings = OpenAISettings(
            api_key=_get("OPENAI_API_KEY"),
            model=model,
            max_output_tokens=int(tokens),
            reasoning_effort=effort,  # type: ignore[arg-type]
            image_detail=detail,  # type: ignore[arg-type]
            input_price=prices[0],
            output_price=prices[1],
        )
        adapter = self._shared(("openai", settings), lambda: OpenAILLM(settings))
        return self._metered(role, adapter, "openai", model)
