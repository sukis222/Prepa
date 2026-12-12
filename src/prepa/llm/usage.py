"""Per-call accounting: tokens, cost and latency of every model call, by role.

Adapters call report_usage() after a provider answer; MeteredLLM opens a fresh record
for each call, times it and logs one line. Prompts, answers and keys are never logged.
"""

import logging
import time
from collections.abc import Callable, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Protocol

from prepa.agents.contracts import ImageInput, VisionLLM

from .errors import LLMError

logger = logging.getLogger("prepa.llm.usage")


@dataclass
class CallRecord:
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_usd: float | None = None


@dataclass
class RoleTotals:
    calls: int = 0
    errors: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    calls_without_cost: int = 0


_current: ContextVar[CallRecord | None] = ContextVar("prepa_llm_call", default=None)


def _count(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def report_usage(
    *, input_tokens: object = None, output_tokens: object = None, cost_usd: object = None
) -> None:
    """Record what the provider reported for the current call; no-op outside MeteredLLM."""

    record = _current.get()
    if record is None:
        return
    record.input_tokens = _count(input_tokens)
    record.output_tokens = _count(output_tokens)
    if isinstance(cost_usd, int | float) and not isinstance(cost_usd, bool) and cost_usd >= 0:
        record.cost_usd = float(cost_usd)


class Adapter(VisionLLM, Protocol):
    async def check_model(self) -> None: ...

    async def aclose(self) -> None: ...


class MeteredLLM:
    """Role-labelled view of a shared adapter. Implements StructuredLLM and VisionLLM."""

    def __init__(
        self,
        inner: Adapter,
        *,
        role: str,
        provider: str,
        model: str,
        totals: RoleTotals,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        self.inner = inner
        self.role = role
        self.provider = provider
        self.model = model
        self.totals = totals
        self._clock = clock

    async def check_model(self) -> None:
        await self.inner.check_model()

    async def generate(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        response_schema: dict[str, Any],
        images: Sequence[ImageInput] = (),
    ) -> str | dict[str, Any]:
        record = CallRecord()
        token = _current.set(record)
        started = self._clock()
        outcome = "ok"
        try:
            if images:
                return await self.inner.generate(
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    response_schema=response_schema,
                    images=images,
                )
            # Without images the call stays a plain StructuredLLM call.
            return await self.inner.generate(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                response_schema=response_schema,
            )
        except LLMError as error:
            outcome = error.code
            raise
        except TimeoutError:
            outcome = "timeout"
            raise
        finally:
            _current.reset(token)
            self._account(record, outcome, self._clock() - started)

    def _account(self, record: CallRecord, outcome: str, seconds: float) -> None:
        totals = self.totals
        totals.calls += 1
        totals.errors += outcome != "ok"
        totals.input_tokens += record.input_tokens or 0
        totals.output_tokens += record.output_tokens or 0
        if record.cost_usd is None:
            totals.calls_without_cost += 1
        else:
            totals.cost_usd += record.cost_usd
        logger.info(
            "llm_call role=%s provider=%s model=%s outcome=%s input_tokens=%s "
            "output_tokens=%s cost_usd=%s latency_s=%.2f",
            self.role,
            self.provider,
            self.model,
            outcome,
            record.input_tokens,
            record.output_tokens,
            "unknown" if record.cost_usd is None else f"{record.cost_usd:.6f}",
            seconds,
        )


@dataclass
class UsageBook:
    by_role: dict[str, RoleTotals] = field(default_factory=dict)

    def for_role(self, role: str) -> RoleTotals:
        return self.by_role.setdefault(role, RoleTotals())
