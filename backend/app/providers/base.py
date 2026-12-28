"""
Shared provider contract and token estimation helpers.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class ToolCallData:
    id: str
    name: str
    arguments: str  # JSON string


@dataclass
class LLMCallResult:
    content: str
    tool_calls: list[ToolCallData] = field(default_factory=list)
    ttft_ms: float | None = None
    e2e_ms: float = 0.0
    generation_ms: float | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    token_source: str = "provider"  # "provider" | "estimated"
    finish_reason: str | None = None
    raw_usage: dict[str, Any] = field(default_factory=dict)


def estimate_tokens(text: str) -> int:
    """Lightweight language-agnostic token estimate when provider omits usage."""
    if not text:
        return 0
    # CJK chars roughly ~1-1.5 tokens/char; ASCII ~4 chars/token
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return max(1, int(math.ceil(cjk * 1.3 + other / 4.0)))


def estimate_messages_tokens(messages: list[dict[str, Any]]) -> int:
    total = 0
    for m in messages:
        content = m.get("content")
        if isinstance(content, str):
            total += estimate_tokens(content) + 4
        elif isinstance(content, list):
            total += estimate_tokens(str(content)) + 4
        if m.get("tool_calls"):
            total += estimate_tokens(str(m["tool_calls"]))
    return max(1, total)


class LLMProvider(Protocol):
    async def chat(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        base_url: str | None,
        api_key: str | None,
        params: dict[str, Any],
        stream: bool,
        timeout_ms: int,
        tools: list[dict[str, Any]] | None = None,
        context_meta: dict[str, Any] | None = None,
    ) -> LLMCallResult: ...
