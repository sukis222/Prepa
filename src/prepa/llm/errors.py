"""Sanitized provider error shared by all model adapters."""

from typing import Literal

FinishReason = Literal["stop", "length", "content_filter", "tool_calls", "error", "unknown"]


class LLMError(RuntimeError):
    """Sanitized provider failure. Never includes a key, prompt or provider response."""

    def __init__(
        self, code: str, *, finish_reason: object = None, provider: str = "OpenRouter"
    ) -> None:
        self.code = code
        self.finish_reason: FinishReason | None = None
        if finish_reason is not None:
            # Only normalized public enums may cross the provider error boundary.
            # Never preserve native_finish_reason, response content or arbitrary strings.
            match finish_reason:
                case "stop" | "length" | "content_filter" | "tool_calls" | "error":
                    self.finish_reason = finish_reason
                case _:
                    self.finish_reason = "unknown"
        super().__init__(f"{provider}: {code}")
