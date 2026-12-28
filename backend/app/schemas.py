"""
Pydantic schemas & YAML/JSON parser for declarative LLM evaluation suites.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

ENV_VAR_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def resolve_env_placeholders(value: str | None) -> str | None:
    if not value:
        return value
    return ENV_VAR_PATTERN.sub(lambda m: os.environ.get(m.group(1), ""), value)


class PricingSpec(BaseModel):
    input_per_1m: float = Field(default=0.0, ge=0.0)
    output_per_1m: float = Field(default=0.0, ge=0.0)


class _ProviderSpec(BaseModel):
    @model_validator(mode="before")
    @classmethod
    def provider_defaults(cls, data: Any) -> Any:
        if isinstance(data, dict):
            if data.get("provider") == "anthropic":
                return {"base_url": "https://api.anthropic.com/v1", "api_key_env": "ANTHROPIC_API_KEY", **data}
            if data.get("provider") == "ollama":
                return {"base_url": "http://localhost:11434", "api_key_env": None, **data}
        return data


class JudgeSpec(_ProviderSpec):
    provider: Literal["openai_compat", "anthropic", "ollama", "mock"] = "openai_compat"
    model: str = "gpt-4o-mini"
    base_url: str | None = "https://api.openai.com/v1"
    api_key: str | None = None
    api_key_env: str | None = "OPENAI_API_KEY"
    timeout_ms: int = Field(default=30000, ge=1000, le=300000)


class DefaultsSpec(BaseModel):
    repeat: int = Field(default=1, ge=1, le=20)
    warmup: int = Field(default=0, ge=0, le=10)
    concurrency: int = Field(default=4, ge=1, le=64)
    timeout_ms: int = Field(default=30000, ge=1000, le=300000)
    stream: bool = True
    max_tool_turns: int = Field(default=4, ge=1, le=12)
    judge_drop_threshold: float = Field(default=0.15, ge=0.01, le=1.0)
    judge: JudgeSpec | None = None


class TargetSpec(_ProviderSpec):
    id: str = Field(..., min_length=1, max_length=64)
    role: Literal["baseline", "canary", "candidate"] = "candidate"
    provider: Literal["openai_compat", "anthropic", "ollama", "mock"] = "openai_compat"
    model: str = Field(..., min_length=1)
    base_url: str | None = "https://api.openai.com/v1"
    api_key: str | None = None
    api_key_env: str | None = "OPENAI_API_KEY"
    system_prompt: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    pricing: PricingSpec | None = None
    # Mock-only tuning (ignored by openai_compat)
    mock_profile: Literal["baseline", "canary_regressed", "canary_fast_clean", "flaky"] | None = None


class MockToolSpec(BaseModel):
    name: str = Field(..., min_length=1)
    description: str = ""
    parameters: dict[str, Any] = Field(default_factory=lambda: {"type": "object", "properties": {}})
    mock_response: Any = Field(default_factory=dict)
    mock_latency_ms: int = Field(default=80, ge=0, le=30000)
    mock_error: str | None = None


class EvaluatorSpec(BaseModel):
    type: Literal["exact", "regex", "json_schema", "llm_judge", "tool_call"]
    expected_tool: str | None = None
    expected_tools: list[str] | None = None
    args_schema: dict[str, Any] | None = None
    forbid_extra_tools: bool = False
    max_calls: int | None = Field(default=None, ge=1)
    # exact
    expected: str | None = None
    trim: bool = True
    ignore_case: bool = False
    # regex
    pattern: str | None = None
    flags: str = ""
    # json_schema
    schema_def: dict[str, Any] | None = Field(default=None, alias="schema")
    strict: bool = False
    # llm_judge
    rubric: str | None = None
    pass_threshold: float = Field(default=0.8, ge=0.0, le=1.0)
    required: bool = True

    model_config = {"populate_by_name": True}

    @model_validator(mode="after")
    def validate_evaluator_fields(self) -> "EvaluatorSpec":
        if self.type == "tool_call" and not any(
            name.strip() for name in [self.expected_tool or "", *(self.expected_tools or [])]
        ):
            raise ValueError("tool_call evaluator requires 'expected_tool' or 'expected_tools'")
        if self.type == "exact" and self.expected is None:
            raise ValueError("exact evaluator requires 'expected'")
        if self.type == "regex" and not self.pattern:
            raise ValueError("regex evaluator requires 'pattern'")
        if self.type == "json_schema" and not self.schema_def:
            raise ValueError("json_schema evaluator requires 'schema'")
        if self.type == "llm_judge" and not self.rubric:
            raise ValueError("llm_judge evaluator requires 'rubric'")
        return self


class CaseSpec(BaseModel):
    id: str = Field(..., min_length=1, max_length=128)
    tags: list[str] = Field(default_factory=list)
    system: str | None = None
    input: str | None = None
    messages: list[dict[str, Any]] | None = None
    mock_tools: list[MockToolSpec] = Field(default_factory=list)
    evaluators: list[EvaluatorSpec] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_input_or_messages(self) -> "CaseSpec":
        if not self.input and not self.messages:
            raise ValueError(f"case '{self.id}' must define either 'input' or 'messages'")
        return self


class SuiteSpec(BaseModel):
    version: str = "0.1"
    name: str = Field(..., min_length=1, max_length=128)
    description: str = ""
    defaults: DefaultsSpec = Field(default_factory=DefaultsSpec)
    targets: list[TargetSpec] = Field(..., min_length=1)
    cases: list[CaseSpec] = Field(..., min_length=1)

    @field_validator("targets")
    @classmethod
    def unique_target_ids(cls, targets: list[TargetSpec]) -> list[TargetSpec]:
        ids = [t.id for t in targets]
        if len(ids) != len(set(ids)):
            raise ValueError("target ids must be unique")
        return targets

    @field_validator("cases")
    @classmethod
    def unique_case_ids(cls, cases: list[CaseSpec]) -> list[CaseSpec]:
        ids = [c.id for c in cases]
        if len(ids) != len(set(ids)):
            raise ValueError("case ids must be unique")
        return cases


def parse_suite_document(raw_content: str, fmt: str | None = None) -> tuple[SuiteSpec, str]:
    """Parse raw YAML or JSON string into a validated SuiteSpec and detected format."""
    stripped = raw_content.strip()
    if not stripped:
        raise ValueError("测试集内容不能为空")

    detected_fmt = fmt
    if not detected_fmt:
        detected_fmt = "json" if stripped.startswith("{") else "yaml"

    if detected_fmt == "json":
        data = json.loads(stripped)
    else:
        data = yaml.safe_load(stripped)

    if not isinstance(data, dict):
        raise ValueError("测试集根节点必须是对象（YAML mapping 或 JSON object）")

    spec = SuiteSpec.model_validate(data)
    return spec, detected_fmt


# --- API Request Models ---

class SuiteUpsertRequest(BaseModel):
    raw_content: str
    format: Literal["yaml", "json"] | None = None


class CreateRunRequest(BaseModel):
    suite_id: str
    label: str = ""
    concurrency: int | None = Field(default=None, ge=1, le=64)
    target_ids: list[str] | None = None
    repeat: int | None = Field(default=None, ge=1, le=20)
    case_ids: list[str] | None = None
    parent_run_id: str | None = None
    api_key_overrides: dict[str, str] = Field(default_factory=dict)


class IngestSpanSpec(BaseModel):
    id: str | None = None
    parent_span_id: str | None = None
    name: str = Field(min_length=1)
    kind: Literal["root", "llm", "tool", "evaluator"] = "llm"
    status: Literal["ok", "error"] = "ok"
    start_ms: float = Field(default=0.0, ge=0)
    end_ms: float | None = Field(default=None, ge=0)
    duration_ms: float | None = Field(default=None, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    ttft_ms: float | None = None
    model: str | None = None
    input: Any = None
    output: Any = None
    error_message: str | None = None
    error_traceback: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class IngestTraceRequest(BaseModel):
    trace_id: str | None = None
    service_name: str = "agent-app"
    name: str = "agent.request"
    status: Literal["ok", "error", "timeout"] = "ok"
    model: str = ""
    system_prompt: str | None = None
    input_text: str | None = None
    output_text: str | None = None
    error_message: str | None = None
    ttft_ms: float | None = None
    e2e_ms: float | None = Field(default=None, ge=0)
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    cost_usd: float | None = Field(default=None, ge=0)
    tags: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    spans: list[IngestSpanSpec] = Field(default_factory=list)


class PromoteTraceRequest(BaseModel):
    suite_id: str
    case_id: str | None = Field(default=None, min_length=1, max_length=128)
    tags: list[str] = Field(default_factory=list)
    include_mock_tools: bool = True
    add_json_schema: bool = True
    judge_rubric: str | None = None


class PlaygroundVariantSpec(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    label: str | None = None
    provider: Literal["openai_compat", "anthropic", "ollama", "mock"] = "mock"
    model: str = Field(min_length=1)
    base_url: str | None = None
    api_key: str | None = None
    api_key_env: str | None = None
    system_prompt: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    pricing: PricingSpec | None = None
    mock_profile: Literal["baseline", "canary_regressed", "canary_fast_clean", "flaky"] | None = None


class PlaygroundRunRequest(BaseModel):
    input: str = Field(min_length=1)
    variants: list[PlaygroundVariantSpec] = Field(min_length=1, max_length=4)
    evaluators: list[EvaluatorSpec] = Field(default_factory=list)
    stream: bool = True
    timeout_ms: int = Field(default=30000, ge=1000, le=300000)
    save_live_traces: bool = True
    judge: JudgeSpec | None = None


class ProviderTestRequest(BaseModel):
    provider: Literal["openai_compat", "anthropic", "ollama", "mock"]
    model: str
    base_url: str | None = None
    api_key: str | None = None
    api_key_env: str | None = None
    timeout_ms: int = Field(default=15000, gt=0)
