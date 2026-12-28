"""
Provider registry for EvalTrace.
"""

from __future__ import annotations

from .anthropic import AnthropicProvider
from .ollama import OllamaProvider
from .base import LLMProvider
from .mock import MockProvider
from .openai_compat import OpenAICompatProvider

_PROVIDERS: dict[str, LLMProvider] = {
    "openai_compat": OpenAICompatProvider(),
    "mock": MockProvider(),
    "anthropic": AnthropicProvider(),
    "ollama": OllamaProvider(),
}


def get_provider(name: str) -> LLMProvider:
    provider = _PROVIDERS.get(name)
    if not provider:
        raise ValueError(f"Unsupported provider '{name}'. Available: {list(_PROVIDERS)}")
    return provider


async def close_providers() -> None:
    for provider in _PROVIDERS.values():
        close = getattr(provider, "aclose", None)
        if close:
            await close()
