"""Ollama native chat and NDJSON streaming."""

from __future__ import annotations

import copy
import json
import time
from typing import Any

from .base import LLMCallResult, ToolCallData, estimate_messages_tokens, estimate_tokens
from .openai_compat import PooledProvider


def _conversation(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    turns = copy.deepcopy(messages)
    names = {}
    for message in turns:
        for call in message.get("tool_calls") or []:
            fn = call["function"]
            if call.get("id"):
                names[call["id"]] = fn["name"]
            if isinstance(fn.get("arguments"), str):
                fn["arguments"] = json.loads(fn["arguments"] or "{}")
        if message.get("role") == "tool" and message.get("tool_call_id") in names:
            message["tool_name"] = names[message["tool_call_id"]]
    return turns


class OllamaProvider(PooledProvider):
    async def chat(
        self, *, model: str, messages: list[dict[str, Any]], base_url: str | None,
        api_key: str | None, params: dict[str, Any], stream: bool, timeout_ms: int,
        tools: list[dict[str, Any]] | None = None, context_meta: dict[str, Any] | None = None,
    ) -> LLMCallResult:
        url = (base_url or "http://localhost:11434").rstrip("/")
        if not url.endswith("/api/chat"):
            url += "/chat" if url.endswith("/api") else "/api/chat"
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        payload = {"model": model, "messages": _conversation(messages), "stream": stream}
        options = dict(params.get("options") or {})
        for key, value in params.items():
            if key in ("format", "keep_alive", "think"):
                payload[key] = value
            elif key != "options":
                options["num_predict" if key == "max_tokens" else key] = value
        if options:
            payload["options"] = options
        if tools:
            payload["tools"] = tools

        pieces = []
        calls = []
        usage = {}
        first = last = None
        client = self.client
        start = time.perf_counter()
        async with client.stream("POST", url, headers=headers, json=payload, timeout=timeout_ms / 1000) as resp:
            resp.raise_for_status()
            async for data in _responses(resp, stream):
                if "error" in data:
                    raise RuntimeError(str(data["error"]))
                message = data.get("message") or {}
                if stream and (message.get("content") or message.get("tool_calls")):
                    last = time.perf_counter()
                    if first is None:
                        first = last
                pieces.append(message.get("content") or "")
                for tc in message.get("tool_calls") or []:
                    fn = tc["function"]
                    args = fn.get("arguments", {})
                    calls.append(ToolCallData(
                        id=tc.get("id") or f"call_{len(calls)}", name=fn["name"],
                        arguments=args if isinstance(args, str) else json.dumps(args, ensure_ascii=False),
                    ))
                usage.update({k: v for k, v in data.items() if k.endswith(("_count", "_duration"))})
                if data.get("done") or not stream:
                    reason = data.get("done_reason")
                    break
            else:
                raise RuntimeError("Ollama stream truncated before completion")

        text = "".join(pieces)
        duration = usage.get("eval_duration")
        gen_ms = duration / 1_000_000 if duration is not None else None
        if gen_ms is None and first is not None and last > first:
            gen_ms = (last - first) * 1000
        in_count, out_count = usage.get("prompt_eval_count"), usage.get("eval_count")
        return LLMCallResult(
            content=text, tool_calls=calls, finish_reason=reason, raw_usage=usage,
            ttft_ms=(first - start) * 1000 if first is not None else None,
            e2e_ms=(time.perf_counter() - start) * 1000, generation_ms=gen_ms,
            input_tokens=in_count if in_count is not None else estimate_messages_tokens(messages),
            output_tokens=out_count if out_count is not None else estimate_tokens(text + "".join(c.arguments for c in calls)),
            token_source="provider" if None not in (in_count, out_count) else "estimated",
        )


async def _responses(response, stream: bool):
    if stream:
        async for line in response.aiter_lines():
            if line.strip():
                yield json.loads(line)
    else:
        yield json.loads(await response.aread())
