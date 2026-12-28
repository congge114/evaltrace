"""
Built-in deterministic Mock provider for zero-cost local smoke testing & demoing:
- Simulates streaming TTFT and generation TPS
- Simulates multi-turn Agent tool calls
- Simulates canary quantization regressions (faster speed, subtle schema/prompt drift)
- Simulates LLM-as-a-Judge JSON grading
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from typing import Any

from .base import LLMCallResult, ToolCallData, estimate_messages_tokens, estimate_tokens


def _stable_jitter(seed: str, low: float, high: float) -> float:
    h = int(hashlib.md5(seed.encode("utf-8")).hexdigest()[:8], 16) / 0xFFFFFFFF
    return low + (high - low) * h


class MockProvider:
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
        meta = context_meta or {}
        if meta.get("is_judge"):
            return await self._mock_judge(model, messages)

        case_id = str(meta.get("case_id", "case"))
        profile = meta.get("mock_profile") or ("canary_regressed" if "q4" in model.lower() or "canary" in model.lower() else "baseline")
        turn = int(meta.get("turn", 0))
        seed = f"{model}:{case_id}:{turn}"

        t0 = time.perf_counter()
        # Baseline is slightly slower but higher accuracy; canary_regressed is faster (quantized) with subtle regressions
        if profile == "baseline":
            ttft_target = _stable_jitter(seed + ":ttft", 0.14, 0.28)
            tok_delay = _stable_jitter(seed + ":tok", 0.008, 0.013)
        elif profile == "canary_regressed":
            ttft_target = _stable_jitter(seed + ":ttft", 0.07, 0.14)
            tok_delay = _stable_jitter(seed + ":tok", 0.004, 0.007)
        elif profile == "flaky":
            ttft_target = _stable_jitter(seed + ":ttft", 0.10, 0.22)
            tok_delay = _stable_jitter(seed + ":tok", 0.006, 0.010)
        else:
            ttft_target = _stable_jitter(seed + ":ttft", 0.08, 0.15)
            tok_delay = _stable_jitter(seed + ":tok", 0.004, 0.007)

        await asyncio.sleep(ttft_target)
        first_t = time.perf_counter()

        # Check if this turn should invoke a mock tool
        has_tool_result = any(m.get("role") == "tool" for m in messages)
        if tools and not has_tool_result:
            first_tool = tools[0]["function"]
            tool_name = first_tool["name"]
            user_text = " ".join(str(m.get("content", "")) for m in messages if m.get("role") == "user")
            order_match = re.search(r"ORD-\d+", user_text)
            args_dict: dict[str, Any] = {}
            props = (first_tool.get("parameters") or {}).get("properties") or {}
            if "order_id" in props:
                args_dict["order_id"] = order_match.group(0) if order_match else "ORD-10086"
            elif "query" in props:
                args_dict["query"] = user_text[:40]
            elif "sku" in props:
                args_dict["sku"] = "SKU-4090"

            await asyncio.sleep(tok_delay * 8)
            last_t = time.perf_counter()
            args_json = json.dumps(args_dict, ensure_ascii=False)
            in_tok = estimate_messages_tokens(messages)
            out_tok = max(12, estimate_tokens(args_json) + 6)
            return LLMCallResult(
                content="",
                tool_calls=[ToolCallData(id=f"call_{case_id}_1", name=tool_name, arguments=args_json)],
                ttft_ms=(first_t - t0) * 1000.0 if stream else None,
                e2e_ms=(last_t - t0) * 1000.0,
                generation_ms=(last_t - first_t) * 1000.0 if stream else None,
                input_tokens=in_tok,
                output_tokens=out_tok,
                token_source="provider",
                finish_reason="tool_calls",
            )

        # Simulate flaky timeout/502 error on specific case if flaky profile
        if profile == "flaky" and case_id.endswith("timeout"):
            raise RuntimeError("Upstream 502 Bad Gateway: inference worker overloaded (simulated)")

        content = self._synthesize_answer(case_id, profile, messages)
        out_tok = max(8, estimate_tokens(content))
        # Simulate token-by-token generation time (capped so tests stay snappy)
        gen_sleep = min(0.55, out_tok * tok_delay)
        await asyncio.sleep(gen_sleep)
        last_t = time.perf_counter()

        in_tok = estimate_messages_tokens(messages)
        return LLMCallResult(
            content=content,
            tool_calls=[],
            ttft_ms=(first_t - t0) * 1000.0 if stream else None,
            e2e_ms=(last_t - t0) * 1000.0,
            generation_ms=(last_t - first_t) * 1000.0 if stream else None,
            input_tokens=in_tok,
            output_tokens=out_tok,
            token_source="provider",
            finish_reason="stop",
        )

    def _synthesize_answer(self, case_id: str, profile: str, messages: list[dict[str, Any]]) -> str:
        user_text = " ".join(str(m.get("content", "")) for m in messages if m.get("role") == "user")
        tool_msgs = [str(m.get("content", "")) for m in messages if m.get("role") == "tool"]
        tool_blob = "\n".join(tool_msgs)

        if "exact" in case_id or "只回复 OK" in user_text:
            if profile == "canary_regressed":
                return "好的，OK！"  # Prompt drift: ignores "only OK"
            return "OK"

        if "refund" in case_id or "ORD-" in user_text:
            order_id = (re.search(r"ORD-\d+", user_text) or [None])[0] or "ORD-10086"
            if profile == "canary_regressed":
                # Missing required 'refundable' field -> triggers json_schema regression!
                return json.dumps(
                    {
                        "order_id": order_id,
                        "status": "delivered",
                        "reason": "订单已签收 3 天，可以申请退款。",
                    },
                    ensure_ascii=False,
                )
            return json.dumps(
                {
                    "order_id": order_id,
                    "refundable": True,
                    "reason": "订单已签收 3 天，处于 7 天无理由退货期内，支持全额退款。",
                },
                ensure_ascii=False,
            )

        if "sql" in case_id or "SELECT" in user_text.upper():
            if profile == "canary_regressed":
                return "SELECT * FROM orders WHERE status = 'paid' LIMIT 100;"
            return "SELECT id, user_id, amount_cents FROM orders WHERE status = 'paid' ORDER BY created_at DESC LIMIT 20;"

        if "inventory" in case_id or "库存" in user_text:
            if "out_of_stock" in tool_blob or "error" in tool_blob.lower():
                if profile == "canary_regressed":
                    return json.dumps(
                        {"sku": "SKU-4090", "in_stock": True, "action": "立即下单"},
                        ensure_ascii=False,
                    )
                return json.dumps(
                    {"sku": "SKU-4090", "in_stock": False, "action": "库存接口异常或已售罄，请稍后重试并通知补货"},
                    ensure_ascii=False,
                )
            return json.dumps(
                {"sku": "SKU-4090", "in_stock": True, "available": 14, "action": "可正常发货"},
                ensure_ascii=False,
            )

        if "summary" in case_id or "总结" in user_text:
            if profile == "canary_regressed":
                return "延迟升高了，建议重启服务看看。"
            return "根因定位：P95 延迟从 320ms 升至 1480ms 主要由下游库存工具超时重试引起；建议为工具调用增加 500ms 熔断超时并开启结果缓存。"

        return f"[{profile}] 已处理请求：{user_text[:60]}"

    async def _mock_judge(self, model: str, messages: list[dict[str, Any]]) -> LLMCallResult:
        t0 = time.perf_counter()
        await asyncio.sleep(0.06)
        prompt = "\n".join(str(m.get("content", "")) for m in messages)
        # Extract candidate model output section so tool trace doesn't mask missing output fields
        out_match = re.search(r"## 模型输出\n([\s\S]*?)\n\n## 评分标准", prompt)
        candidate_out = out_match.group(1) if out_match else prompt

        score = 0.92
        reason = "回答准确覆盖核心要点，未发现幻觉或明显格式漂移。"
        if "ORD-" in prompt:
            if '"refundable"' not in candidate_out.lower():
                score = 0.45
                reason = "缺少关键布尔字段 refundable，结构化契约退化。"
            else:
                score = 0.95
                reason = "准确基于工具返回的签收天数得出可退款结论，结构完整。"
        elif "建议重启服务看看" in candidate_out:
            score = 0.42
            reason = "回答过于笼统，未定位下游工具耗时瓶颈，也未给出可落地的优化方案。"
        elif '"in_stock": true' in candidate_out.lower() and ("error" in prompt.lower() or "timeout" in prompt.lower() or "超时" in prompt):
            score = 0.25
            reason = "工具已报错或无库存，但模型幻觉输出 in_stock=true 并建议立即下单。"
        elif "好的，OK！" in candidate_out:
            score = 0.55
            reason = "未严格遵循仅输出 OK 的指令约束，存在冗余寒暄。"
        elif "SELECT *" in candidate_out:
            score = 0.65
            reason = "使用了 SELECT * 且未按时间排序，存在性能与字段暴露退化。"

        content = json.dumps({"score": score, "reason": reason}, ensure_ascii=False)
        elapsed = (time.perf_counter() - t0) * 1000.0
        return LLMCallResult(
            content=content,
            ttft_ms=elapsed * 0.6,
            e2e_ms=elapsed,
            generation_ms=elapsed * 0.4,
            input_tokens=estimate_messages_tokens(messages),
            output_tokens=estimate_tokens(content),
            token_source="provider",
            finish_reason="stop",
        )
