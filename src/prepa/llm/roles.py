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
from .openrouter import OpenRouterLLM, OpenRouterSettings, TutoringSummarySettings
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
        if provider not in ("openrouter", "ollama", "auto"):
            raise ValueError("LLM_PROVIDER должен быть openrouter, ollama или auto")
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
        settings = OpenRouterSettings.from_env()
        adapter = self._openrouter(settings)
        return self._metered(Role.TUTORING_ROUTER, adapter, "openrouter", settings.model)

    def _tutoring_summary(self) -> MeteredLLM | None:
        if _get("TUTORING_SUMMARIZER", "local") != "openrouter":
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

    def _direct(self, role: Role, prefix: str, max_tokens: int) -> MeteredLLM | None:
        """A role on the direct OpenAI API or local Ollama, configured by PREFIX_* variables."""
        model = _get(f"{prefix}_MODEL")
        if not model:
            return None
        provider = _get(f"{prefix}_PROVIDER", "openai").lower()
        if provider == "openai":
            effort = _get(f"{prefix}_REASONING") or None
            detail = _get(f"{prefix}_IMAGE_DETAIL", "high")
            tokens = _get(f"{prefix}_MAX_TOKENS", str(max_tokens))
            if effort not in (None, "minimal", "low", "medium", "high"):
                raise ValueError(f"{prefix}_REASONING: minimal, low, medium или high")
            if detail not in ("low", "high", "auto"):
                raise ValueError(f"{prefix}_IMAGE_DETAIL: low, high или auto")
            if not tokens.isdigit():
                raise ValueError(f"{prefix}_MAX_TOKENS: целое число")
            settings = OpenAISettings(
                api_key=_get("OPENAI_API_KEY"),
                model=model,
                max_output_tokens=int(tokens),
                reasoning_effort=effort,  # type: ignore[arg-type]
                image_detail=detail,  # type: ignore[arg-type]
                input_price=_float(f"{prefix}_INPUT_PRICE"),
                output_price=_float(f"{prefix}_OUTPUT_PRICE"),
            )
            adapter = self._shared(("openai", settings), lambda: OpenAILLM(settings))
            return self._metered(role, adapter, "openai", model)
        if provider == "ollama":
            local = OllamaSettings(model=model)
            return self._metered(role, self._ollama(local), "ollama", model)
        raise ValueError(f"{prefix}_PROVIDER: openai или ollama")
