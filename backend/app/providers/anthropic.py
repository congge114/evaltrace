"""Anthropic Messages adapter for OpenAI-style conversations."""

from __future__ import annotations

import json
import time
from typing import Any

from .base import LLMCallResult, ToolCallData, estimate_messages_tokens, estimate_tokens
from .openai_compat import PooledProvider, sse_events


def _conversation(messages: list[dict[str, Any]]) -> dict[str, Any]:
    system = []
    turns = []
    for message in messages:
        role = message["role"]
        content = message.get("content") or ""
        if role == "system":
            system.extend(content if isinstance(content, list) else [{"type": "text", "text": content}])
            continue
        if role == "tool":
            block = {"type": "tool_result", "tool_use_id": message["tool_call_id"], "content": content}
            if turns and turns[-1]["role"] == "user" and isinstance(turns[-1]["content"], list):
                turns[-1]["content"].append(block)
            else:
                turns.append({"role": "user", "content": [block]})
            continue
        if message.get("tool_calls"):
            blocks = list(content) if isinstance(content, list) else []
            if content and isinstance(content, str):
                blocks.append({"type": "text", "text": content})
            for call in message["tool_calls"]:
                fn = call["function"]
                args = fn.get("arguments") or "{}"
                blocks.append({"type": "tool_use", "id": call["id"], "name": fn["name"],
                               "input": json.loads(args) if isinstance(args, str) else args})
            content = blocks
        turns.append({"role": role, "content": content})
    payload = {"messages": turns}
    if system:
        payload["system"] = ("\n\n".join(b["text"] for b in system)
                             if all(b.get("type") == "text" for b in system) else system)
    return payload


class AnthropicProvider(PooledProvider):
    async def chat(
        self, *, model: str, messages: list[dict[str, Any]], base_url: str | None,
        api_key: str | None, params: dict[str, Any], stream: bool, timeout_ms: int,
        tools: list[dict[str, Any]] | None = None, context_meta: dict[str, Any] | None = None,
    ) -> LLMCallResult:
        url = (base_url or "https://api.anthropic.com/v1").rstrip("/")
        if not url.endswith("/messages"):
            url += "/messages"
        headers = {"anthropic-version": "2023-06-01", "x-api-key": api_key or ""}
        payload = {"max_tokens": 1024, **params, "model": model, "stream": stream, **_conversation(messages)}
        if tools:
            payload["tools"] = [
                {"name": fn["name"], "description": fn.get("description", ""),
                 "input_schema": fn.get("parameters", {"type": "object"})}
                for fn in (tool["function"] for tool in tools)
            ]

        blocks: dict[int, dict[str, Any]] = {}
        usage: dict[str, Any] = {}
        reason = None
        first = last = None
        client = self.client
        start = time.perf_counter()
        async with client.stream("POST", url, headers=headers, json=payload, timeout=timeout_ms / 1000) as resp:
            resp.raise_for_status()
            if stream:
                async for event in sse_events(resp):
                    if event is None:
                        raise RuntimeError("Missing Anthropic message_stop")
                    kind = event.get("type")
                    index = event.get("index", 0)
                    if kind == "message_start":
                        usage.update(event["message"].get("usage") or {})
                    elif kind == "content_block_start":
                        block = blocks[index] = event["content_block"]
                        if block.get("text") or block["type"] == "tool_use":
                            last = time.perf_counter()
                            if first is None:
                                first = last
                    elif kind == "content_block_delta":
                        delta = event["delta"]
                        if delta["type"] == "text_delta":
                            key, piece = "text", delta["text"]
                        elif delta["type"] == "input_json_delta":
                            key, piece = "arguments", delta["partial_json"]
                        else:
                            continue
                        if piece:
                            last = time.perf_counter()
                            if first is None:
                                first = last
                            block = blocks.setdefault(index, {"type": "text"})
                            block[key] = block.get(key, "") + piece
                    elif kind == "message_delta":
                        usage.update(event.get("usage") or {})
                        reason = event.get("delta", {}).get("stop_reason") or reason
                    elif kind == "message_stop":
                        break
                else:
                    raise RuntimeError("SSE stream truncated before completion")
            else:
                data = json.loads(await resp.aread())
                if "error" in data:
                    raise RuntimeError(str(data["error"]))
                blocks = dict(enumerate(data["content"]))
                usage = data.get("usage") or {}
                reason = data.get("stop_reason")
        elapsed = (time.perf_counter() - start) * 1000
        ordered = [blocks[i] for i in sorted(blocks)]
        text = "".join(b["text"] for b in ordered if b["type"] == "text")
        calls = [
            ToolCallData(id=b["id"], name=b["name"],
                         arguments=b.get("arguments") or json.dumps(b.get("input", {}), ensure_ascii=False))
            for b in ordered if b["type"] == "tool_use"
        ]
        in_count, out_count = usage.get("input_tokens"), usage.get("output_tokens")
        return LLMCallResult(
            content=text, tool_calls=calls, finish_reason=reason, raw_usage=usage,
            ttft_ms=(first - start) * 1000 if first is not None else None, e2e_ms=elapsed,
            generation_ms=(last - first) * 1000 if first is not None and last > first else None,
            input_tokens=in_count if in_count is not None else estimate_messages_tokens(messages),
            output_tokens=out_count if out_count is not None else estimate_tokens(text + "".join(c.arguments for c in calls)),
            token_source="provider" if None not in (in_count, out_count) else "estimated",
        )
