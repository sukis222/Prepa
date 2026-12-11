"""Shared provider adapter."""

from .errors import LLMError
from .openrouter import OpenRouterLLM, OpenRouterSettings
from .roles import ModelRegistry, Role

__all__ = ["LLMError", "ModelRegistry", "OpenRouterLLM", "OpenRouterSettings", "Role"]
