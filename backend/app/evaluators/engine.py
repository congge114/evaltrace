"""
Built-in evaluators: exact, regex, json_schema, tool_call, llm_judge.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from typing import Any, Literal

from jsonschema import Draft202012Validator

from ..providers import get_provider
from ..schemas import EvaluatorSpec, JudgeSpec, resolve_env_placeholders


@dataclass
class EvalVerdict:
    type: str
    passed: bool
    score: float | None  # 0.0 - 1.0
    reason: str
    required: bool = True
    details: dict[str, Any] = field(default_factory=dict)
    # Optional LLM-as-a-Judge telemetry for Trace spans
    judge_input: dict[str, Any] | None = None
    judge_output: dict[str, Any] | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    model: str | None = None
    status: Literal["passed", "failed", "error"] | None = None
    indeterminate: bool = False

    def __post_init__(self) -> None:
        if self.status is None:
            self.status = "passed" if self.passed else "failed"


def _extract_json_payload(text: str, strict: bool) -> Any:
    raw = text.strip()
    if strict:
        return json.loads(raw)
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        match = re.search(r"```(?:json)?\s*([\s\S]*?)```", raw, flags=re.IGNORECASE)
        if match:
            return json.loads(match.group(1).strip())
        # Fallback: locate outermost {...} or [...]
        start_obj, end_obj = raw.find("{"), raw.rfind("}")
        if start_obj != -1 and end_obj > start_obj:
            return json.loads(raw[start_obj : end_obj + 1])
        raise


def _parse_regex_flags(flag_str: str) -> int:
    mapping = {"i": re.IGNORECASE, "m": re.MULTILINE, "s": re.DOTALL}
    flags = 0
    for ch in flag_str.lower():
        flags |= mapping.get(ch, 0)
    return flags


def _check_tool_calls(spec: EvaluatorSpec, calls: list[dict[str, Any]]) -> EvalVerdict:
    expected = set(spec.expected_tools or [])
    if spec.expected_tool:
        expected.add(spec.expected_tool)
    actual = [call["name"] for call in calls]
    problems = []
    if missing := expected.difference(actual):
        problems.append(f"缺少工具 {sorted(missing)}")
    if spec.forbid_extra_tools and (extra := set(actual) - expected):
        problems.append(f"调用了额外工具 {sorted(extra)}")
    if spec.max_calls is not None and len(calls) > spec.max_calls:
        problems.append(f"调用次数 {len(calls)} 超过 max_calls={spec.max_calls}")
    if spec.args_schema is not None:
        validator = Draft202012Validator(spec.args_schema)
        for call in calls:
            if call["name"] not in expected:
                continue
            args = call.get("parsed_arguments", call.get("arguments"))
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except json.JSONDecodeError:
                    problems.append(f"{call['name']} 参数不是合法 JSON")
                    continue
            error = next(validator.iter_errors(args), None)
            if error:
                problems.append(f"{call['name']} 参数校验失败 ({error.json_path}): {error.message}")
    return EvalVerdict(
        type="tool_call", passed=not problems, score=0.0 if problems else 1.0,
        reason="；".join(problems) or "工具调用校验通过", required=spec.required,
        details={"expected_tools": sorted(expected), "actual_tools": actual},
    )


def _judge_error(spec: EvaluatorSpec, reason: str, **telemetry: Any) -> EvalVerdict:
    return EvalVerdict(
        type="llm_judge", passed=False, score=None, status="error", indeterminate=True,
        reason=reason, required=spec.required, **telemetry,
    )


async def run_evaluator(
    spec: EvaluatorSpec,
    *,
    output_text: str,
    case_input: str,
    tool_trace_summary: str,
    judge_spec: JudgeSpec | None,
    api_key_overrides: dict[str, str] | None = None,
    tool_calls_made: list[dict[str, Any]] | None = None,
) -> EvalVerdict:
    if spec.type == "exact":
        actual = output_text.strip() if spec.trim else output_text
        expected = (spec.expected or "").strip() if spec.trim else (spec.expected or "")
        if spec.ignore_case:
            passed = actual.lower() == expected.lower()
        else:
            passed = actual == expected
        reason = "精确匹配通过" if passed else f"期望 '{expected}'，实际 '{actual[:120]}'"
        return EvalVerdict(type="exact", passed=passed, score=1.0 if passed else 0.0, reason=reason, required=spec.required)

    if spec.type == "regex":
        flags = _parse_regex_flags(spec.flags)
        matched = re.search(spec.pattern or "", output_text, flags=flags) is not None
        reason = f"正则 /{spec.pattern}/ 匹配通过" if matched else f"输出未匹配正则 /{spec.pattern}/"
        return EvalVerdict(type="regex", passed=matched, score=1.0 if matched else 0.0, reason=reason, required=spec.required)

    if spec.type == "json_schema":
        try:
            payload = _extract_json_payload(output_text, strict=spec.strict)
        except Exception as exc:
            return EvalVerdict(
                type="json_schema",
                passed=False,
                score=0.0,
                reason=f"无法解析为合法 JSON: {exc}",
                required=spec.required,
            )
        validator = Draft202012Validator(spec.schema_def or {})
        errors = sorted(validator.iter_errors(payload), key=lambda e: list(e.path))
        if not errors:
            return EvalVerdict(type="json_schema", passed=True, score=1.0, reason="JSON Schema 校验通过", required=spec.required)
        first_err = errors[0]
        err_path = ".".join(str(p) for p in first_err.path) or "$"
        return EvalVerdict(
            type="json_schema",
            passed=False,
            score=0.0,
            reason=f"Schema 校验失败 ({err_path}): {first_err.message}",
            required=spec.required,
            details={"errors": [e.message for e in errors[:5]]},
        )

    if spec.type == "tool_call":
        return _check_tool_calls(spec, tool_calls_made or [])

    if spec.type == "llm_judge":
        if not judge_spec:
            return _judge_error(spec, "未配置 defaults.judge，无法执行 LLM-as-a-Judge")
        return await _run_llm_judge(
            spec,
            output_text=output_text,
            case_input=case_input,
            tool_trace_summary=tool_trace_summary,
            judge_spec=judge_spec,
            api_key_overrides=api_key_overrides or {},
        )

    raise ValueError(f"Unsupported evaluator type: {spec.type}")


async def _run_llm_judge(
    spec: EvaluatorSpec,
    *,
    output_text: str,
    case_input: str,
    tool_trace_summary: str,
    judge_spec: JudgeSpec,
    api_key_overrides: dict[str, str],
) -> EvalVerdict:
    api_key = (
        api_key_overrides.get("judge")
        or resolve_env_placeholders(judge_spec.api_key)
        or (resolve_env_placeholders(f"${{{judge_spec.api_key_env}}}") if judge_spec.api_key_env else None)
    )
    base_url = resolve_env_placeholders(judge_spec.base_url)
    judge_messages = [
        {
            "role": "system",
            "content": (
                "You are a strict LLM evaluation judge. Grade the model output against the rubric. "
                'Return ONLY valid JSON: {"score": <float 0.0..1.0>, "reason": "<concise explanation in Chinese>"}.'
            ),
        },
        {
            "role": "user",
            "content": (
                f"## 用户输入\n{case_input}\n\n"
                + (f"## 工具调用记录\n{tool_trace_summary}\n\n" if tool_trace_summary else "")
                + f"## 模型输出\n{output_text}\n\n"
                f"## 评分标准 (Rubric)\n{spec.rubric}\n\n"
                f"通过阈值: {spec.pass_threshold}"
            ),
        },
    ]

    judge_input = {"messages": judge_messages, "model": judge_spec.model}
    try:
        provider = get_provider(judge_spec.provider)
        res = await provider.chat(
            model=judge_spec.model,
            messages=judge_messages,
            base_url=base_url,
            api_key=api_key,
            params={"temperature": 0.0, "max_tokens": 256},
            stream=False,
            timeout_ms=judge_spec.timeout_ms,
            context_meta={"is_judge": True},
        )
    except Exception as exc:
        return _judge_error(spec, f"Judge 请求失败: {exc}", judge_input=judge_input, model=judge_spec.model)

    try:
        parsed = _extract_json_payload(res.content, strict=False)
        score = float(parsed["score"])
        if not math.isfinite(score) or isinstance(parsed["score"], bool):
            raise ValueError("invalid judge score")
        score = max(0.0, min(1.0, score))
        reason = str(parsed.get("reason") or "Judge 未返回理由")
    except Exception as exc:
        return _judge_error(
            spec, f"Judge 输出解析失败: {exc} | 原始输出: {res.content[:180]}",
            judge_input=judge_input, judge_output={"raw": res.content}, model=judge_spec.model,
            input_tokens=res.input_tokens, output_tokens=res.output_tokens,
        )

    passed = score >= spec.pass_threshold
    return EvalVerdict(
        type="llm_judge",
        passed=passed,
        score=round(score, 4),
        reason=reason,
        required=spec.required,
        details={"pass_threshold": spec.pass_threshold, "rubric": spec.rubric},
        judge_input=judge_input,
        judge_output={"raw": res.content, "score": score, "reason": reason},
        input_tokens=res.input_tokens,
        output_tokens=res.output_tokens,
        model=judge_spec.model,
    )
