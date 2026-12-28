"""
OpenAI-compatible streaming & non-streaming chat completions provider.
Covers OpenAI, DeepSeek, vLLM, SGLang, OpenRouter, LiteLLM, SiliconFlow, etc.
"""

from __future__ import annotations

import json
import time
from typing import Any, AsyncIterator

import httpx

from .base import LLMCallResult, ToolCallData, estimate_messages_tokens, estimate_tokens


def _normalize_completions_url(base_url: str | None) -> str:
    base = (base_url or "https://api.openai.com/v1").rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    return f"{base}/chat/completions"


class PooledProvider:
    def __init__(self) -> None:
        self._client: httpx.AsyncClient | None = None

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                limits=httpx.Limits(max_connections=100, max_keepalive_connections=40)
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            client, self._client = self._client, None
            await client.aclose()


def _decode_event(data: str) -> dict[str, Any] | None:
    if data.strip() == "[DONE]":
        return None
    try:
        chunk = json.loads(data)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Invalid SSE JSON: {exc}") from exc
    if not isinstance(chunk, dict):
        raise RuntimeError("Invalid SSE JSON object")
    if "error" in chunk:
        raise RuntimeError(f"SSE error: {chunk['error']}")
    return chunk


async def sse_events(response: httpx.Response) -> AsyncIterator[dict[str, Any] | None]:
    lines: list[str] = []
    async for line in response.aiter_lines():
        if line.startswith("data:"):
            # Some compatible servers omit blank lines between complete objects.
            if lines and lines[-1].rstrip().endswith(("}", "]")):
                try:
                    event = _decode_event("\n".join(lines))
                except RuntimeError as exc:
                    if not isinstance(exc.__cause__, json.JSONDecodeError):
                        raise
                else:
                    yield event
                    lines.clear()
            lines.append(line[5:].removeprefix(" "))
        elif not line and lines:
            yield _decode_event("\n".join(lines))
            lines.clear()
    if lines:
        yield _decode_event("\n".join(lines))


class OpenAICompatProvider(PooledProvider):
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
    ) -> LLMCallResult:
        url = _normalize_completions_url(base_url)
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": stream,
            **params,
        }
        if tools:
            payload["tools"] = tools

        timeout = httpx.Timeout(timeout_ms / 1000.0, connect=min(10.0, timeout_ms / 1000.0))
        if stream:
            return await self._stream_chat(self.client, url, headers, payload, messages, timeout)
        return await self._non_stream_chat(self.client, url, headers, payload, messages, timeout)

    async def _non_stream_chat(
        self,
        client: httpx.AsyncClient,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        messages: list[dict[str, Any]],
        timeout: httpx.Timeout,
    ) -> LLMCallResult:
        t0 = time.perf_counter()
        resp = await client.post(url, headers=headers, json=payload, timeout=timeout)
        e2e_ms = (time.perf_counter() - t0) * 1000.0
        if resp.status_code >= 400:
            raise RuntimeError(f"HTTP {resp.status_code} from {url}: {resp.text[:600]}")

        data = resp.json()
        if "error" in data:
            raise RuntimeError(f"Provider error: {data['error']}")
        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        content = msg.get("content") or ""
        raw_tcs = msg.get("tool_calls") or []
        tool_calls = [
            ToolCallData(
                id=tc.get("id") or f"call_{idx}",
                name=(tc.get("function") or {}).get("name", ""),
                arguments=(tc.get("function") or {}).get("arguments", "{}"),
            )
            for idx, tc in enumerate(raw_tcs)
        ]

        usage = data.get("usage") or {}
        if usage.get("completion_tokens") is not None:
            in_tok = int(usage.get("prompt_tokens") or 0)
            out_tok = int(usage.get("completion_tokens") or 0)
            token_source = "provider"
        else:
            in_tok = estimate_messages_tokens(messages)
            out_tok = estimate_tokens(content + "".join(tc.arguments for tc in tool_calls))
            token_source = "estimated"

        return LLMCallResult(
            content=content,
            tool_calls=tool_calls,
            ttft_ms=None,  # Non-streaming: never conflate with E2E latency
            e2e_ms=e2e_ms,
            generation_ms=None,
            input_tokens=in_tok,
            output_tokens=out_tok,
            token_source=token_source,
            finish_reason=choice.get("finish_reason"),
            raw_usage=usage,
        )

    async def _stream_chat(
        self,
        client: httpx.AsyncClient,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        messages: list[dict[str, Any]],
        timeout: httpx.Timeout,
    ) -> LLMCallResult:
        req_payload = {**payload, "stream_options": {"include_usage": True}}
        try:
            return await self._do_stream(client, url, headers, req_payload, messages, timeout)
        except _StreamOptionsUnsupported:
            # Retry cleanly for OpenAI-compatible servers that reject stream_options
            return await self._do_stream(client, url, headers, payload, messages, timeout)

    async def _do_stream(
        self,
        client: httpx.AsyncClient,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        messages: list[dict[str, Any]],
        timeout: httpx.Timeout,
    ) -> LLMCallResult:
        t0 = time.perf_counter()
        first_chunk_t: float | None = None
        last_chunk_t: float | None = None
        content_parts: list[str] = []
        tc_acc: dict[int, dict[str, str]] = {}
        usage: dict[str, Any] = {}
        finish_reason: str | None = None

        async with client.stream("POST", url, headers=headers, json=payload, timeout=timeout) as resp:
            if resp.status_code == 400 and "stream_options" in payload:
                body = (await resp.aread()).decode("utf-8", errors="replace")
                if "stream_options" in body:
                    raise _StreamOptionsUnsupported()
                raise RuntimeError(f"HTTP 400 from {url}: {body[:600]}")
            if resp.status_code >= 400:
                body = (await resp.aread()).decode("utf-8", errors="replace")
                raise RuntimeError(f"HTTP {resp.status_code} from {url}: {body[:600]}")

            done = False
            async for chunk in sse_events(resp):
                if chunk is None:
                    done = True
                    break
                if chunk.get("usage"):
                    usage = chunk["usage"]

                choices = chunk.get("choices") or []
                if not choices:
                    continue
                choice = choices[0]
                if isinstance(choice.get("finish_reason"), str) and choice["finish_reason"].strip():
                    finish_reason = choice["finish_reason"]
                delta = choice.get("delta") or {}

                piece = delta.get("content")
                delta_tcs = delta.get("tool_calls") or []
                now = time.perf_counter()

                if piece:
                    if first_chunk_t is None:
                        first_chunk_t = now
                    last_chunk_t = now
                    content_parts.append(piece)

                if delta_tcs:
                    if first_chunk_t is None:
                        first_chunk_t = now
                    last_chunk_t = now
                    for tc_delta in delta_tcs:
                        idx = int(tc_delta.get("index", 0))
                        slot = tc_acc.setdefault(idx, {"id": f"call_{idx}", "name": "", "arguments": ""})
                        if tc_delta.get("id"):
                            slot["id"] = tc_delta["id"]
                        fn = tc_delta.get("function") or {}
                        if fn.get("name"):
                            slot["name"] += fn["name"]
                        if fn.get("arguments"):
                            slot["arguments"] += fn["arguments"]

        if not done and not finish_reason:
            raise RuntimeError("SSE stream truncated before completion")

        t_end = time.perf_counter()
        e2e_ms = (t_end - t0) * 1000.0
        ttft_ms = (first_chunk_t - t0) * 1000.0 if first_chunk_t is not None else None
        generation_ms = (
            (last_chunk_t - first_chunk_t) * 1000.0
            if first_chunk_t is not None and last_chunk_t is not None and last_chunk_t > first_chunk_t
            else None
        )

        content = "".join(content_parts)
        tool_calls = [
            ToolCallData(id=v["id"], name=v["name"], arguments=v["arguments"] or "{}")
            for _, v in sorted(tc_acc.items())
        ]

        if usage.get("completion_tokens") is not None:
            in_tok = int(usage.get("prompt_tokens") or 0)
            out_tok = int(usage.get("completion_tokens") or 0)
            token_source = "provider"
        else:
            in_tok = estimate_messages_tokens(messages)
            out_tok = estimate_tokens(content + "".join(tc.arguments for tc in tool_calls))
            token_source = "estimated"

        return LLMCallResult(
            content=content,
            tool_calls=tool_calls,
            ttft_ms=ttft_ms,
            e2e_ms=e2e_ms,
            generation_ms=generation_ms,
            input_tokens=in_tok,
            output_tokens=out_tok,
            token_source=token_source,
            finish_reason=finish_reason,
            raw_usage=usage,
        )


class _StreamOptionsUnsupported(Exception):
    pass
