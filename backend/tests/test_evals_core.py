"""
Unit & end-to-end API tests for EvalTrace v0.1 backend.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.app.evaluators import run_evaluator
from backend.app.main import app
from backend.app.providers.openai_compat import OpenAICompatProvider
from backend.app.runner.metrics import (
    aggregate_target_metrics,
    compute_canary_diff,
    compute_cost_usd,
    compute_tps,
    percentile,
)
from backend.app.schemas import EvaluatorSpec, JudgeSpec, PricingSpec, parse_suite_document

SAMPLE_YAML_PATH = Path(__file__).resolve().parents[2] / "examples" / "sample-canary-suite.yaml"


def test_parse_yaml_and_json_suite():
    raw_yaml = SAMPLE_YAML_PATH.read_text(encoding="utf-8")
    spec, fmt = parse_suite_document(raw_yaml)
    assert fmt == "yaml"
    assert len(spec.targets) == 2
    assert len(spec.cases) == 5

    raw_json = json.dumps(spec.model_dump(mode="json", by_alias=True))
    spec2, fmt2 = parse_suite_document(raw_json)
    assert fmt2 == "json"
    assert spec2.name == spec.name


def test_metrics_formulas():
    assert percentile([], 95) is None
    assert percentile([100.0, 200.0, 300.0, 400.0], 50) == 250.0
    assert percentile([100.0, 200.0, 300.0, 400.0], 95) == 385.0

    # Streaming TPS uses generation_ms when output_tokens > 1
    assert compute_tps(100, generation_ms=2000.0, e2e_ms=3000.0) == 50.0
    # Fallback to e2e_ms when non-streaming (generation_ms is None)
    assert compute_tps(50, generation_ms=None, e2e_ms=2000.0) == 25.0

    # Explicit pricing overrides built-in pricing
    assert compute_cost_usd(1_000_000, 500_000, PricingSpec(input_per_1m=1.0, output_per_1m=2.0), "gpt-4o") == 2.0
    # Built-in fallback pricing
    assert compute_cost_usd(1_000_000, 1_000_000, None, "gpt-4o-mini") == 0.75

    # P50/P95 only counts status=='ok' rows
    agg = aggregate_target_metrics(
        [
            {"status": "ok", "ttft_ms": 100.0, "e2e_ms": 500.0, "tps": 40.0, "input_tokens": 50, "output_tokens": 20, "cost_usd": 0.001, "eval_passed": True, "evaluators": []},
            {"status": "error", "ttft_ms": None, "e2e_ms": 10.0, "tps": None, "input_tokens": 50, "output_tokens": 0, "cost_usd": 0.0, "eval_passed": False, "evaluators": []},
        ],
        wall_clock_ms=1000.0,
    )
    assert agg["request_success_rate"] == 0.5
    assert agg["eval_pass_rate"] == 0.5
    assert agg["e2e_p50_ms"] == 500.0
    assert agg["error_count"] == 1


def test_evaluators_exact_regex_schema_judge():
    async def _run():
        v_exact = await run_evaluator(
            EvaluatorSpec(type="exact", expected="OK", trim=True),
            output_text="  OK \n",
            case_input="say ok",
            tool_trace_summary="",
            judge_spec=None,
        )
        assert v_exact.passed is True

        v_regex = await run_evaluator(
            EvaluatorSpec(type="regex", pattern=r"ORD-\d+"),
            output_text="Order ORD-10086 confirmed",
            case_input="check",
            tool_trace_summary="",
            judge_spec=None,
        )
        assert v_regex.passed is True

        schema_spec = EvaluatorSpec(
            type="json_schema",
            schema={"type": "object", "required": ["order_id", "refundable"]},
        )
        v_json_ok = await run_evaluator(
            schema_spec,
            output_text='```json\n{"order_id": "ORD-1", "refundable": true}\n```',
            case_input="check",
            tool_trace_summary="",
            judge_spec=None,
        )
        assert v_json_ok.passed is True

        v_json_fail = await run_evaluator(
            schema_spec,
            output_text='{"order_id": "ORD-1"}',
            case_input="check",
            tool_trace_summary="",
            judge_spec=None,
        )
        assert v_json_fail.passed is False
        assert "refundable" in v_json_fail.reason

        v_judge = await run_evaluator(
            EvaluatorSpec(type="llm_judge", rubric="必须指出工具耗时问题", pass_threshold=0.8),
            output_text="建议重启服务看看。",
            case_input="总结根因",
            tool_trace_summary="",
            judge_spec=JudgeSpec(provider="mock", model="mock-judge"),
        )
        assert v_judge.passed is False
        assert v_judge.score < 0.8

    asyncio.run(_run())


def test_openai_compat_sse_streaming_parser(monkeypatch):
    """Verify SSE parsing skips empty role frames, measures TTFT, reassembles tool_calls, and reads usage."""
    sse_payload = "\n".join(
        [
            'data: {"id":"1","choices":[{"index":0,"delta":{"role":"assistant"},"finish_reason":null}]}',
            'data: {"id":"1","choices":[{"index":0,"delta":{"content":"Hello "},"finish_reason":null}]}',
            'data: {"id":"1","choices":[{"index":0,"delta":{"content":"world!"},"finish_reason":"stop"}]}',
            'data: {"id":"1","choices":[],"usage":{"prompt_tokens":18,"completion_tokens":6,"total_tokens":24}}',
            "data: [DONE]",
            "",
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/chat/completions")
        return httpx.Response(200, text=sse_payload, headers={"content-type": "text/event-stream"})

    transport = httpx.MockTransport(handler)
    orig_client = httpx.AsyncClient

    def patched_client(*args, **kwargs):
        kwargs["transport"] = transport
        return orig_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", patched_client)

    async def _call():
        provider = OpenAICompatProvider()
        return await provider.chat(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": "hi"}],
            base_url="https://api.example.com/v1",
            api_key="test-key",
            params={},
            stream=True,
            timeout_ms=5000,
        )

    res = asyncio.run(_call())
    assert res.content == "Hello world!"
    assert res.ttft_ms is not None and res.ttft_ms >= 0
    assert res.input_tokens == 18
    assert res.output_tokens == 6
    assert res.token_source == "provider"


def test_end_to_end_closed_loop_api(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "test_evals.db"
    monkeypatch.setenv("EVALS_DB_PATH", str(db_file))

    with TestClient(app) as client:
        # 1. Sample suite auto-seeded on startup
        suites = client.get("/api/suites").json()
        assert len(suites) >= 1
        suite = suites[0]

        # 2. Launch concurrent 2-model canary run
        run_resp = client.post(
            "/api/runs",
            json={"suite_id": suite["id"], "label": "ci-canary-check", "concurrency": 4},
        )
        assert run_resp.status_code == 200
        run_id = run_resp.json()["id"]

        # 3. Poll until run finishes
        deadline = time.time() + 15.0
        run_data = None
        while time.time() < deadline:
            run_data = client.get(f"/api/runs/{run_id}").json()
            if run_data["status"] in ("completed", "failed"):
                break
            time.sleep(0.15)

        assert run_data is not None
        assert run_data["status"] == "completed", f"Run failed: {run_data.get('error_message')}"
        assert run_data["completed_tasks"] == 10  # 2 targets * 5 cases

        # 4. Verify benchmark summary for both targets
        summary = run_data["summary"]
        assert "baseline-q8" in summary
        assert "canary-q4" in summary
        assert summary["baseline-q8"]["eval_pass_rate"] > summary["canary-q4"]["eval_pass_rate"]
        assert summary["baseline-q8"]["ttft_p50_ms"] is not None
        assert summary["canary-q4"]["ttft_p50_ms"] < summary["baseline-q8"]["ttft_p50_ms"]

        # 5. Verify canary regression diff detects degradations
        diff = client.get(f"/api/runs/{run_id}/diff").json()
        assert len(diff["comparisons"]) == 1
        comp = diff["comparisons"][0]
        assert comp["counts"]["regressed"] >= 3

        # 6. Verify Trace Waterfall spans including nested tool error traceback
        results = client.get(f"/api/runs/{run_id}/results").json()
        inv_res = next(r for r in results if r["case_id"] == "inventory-tool-error" and r["target_id"] == "baseline-q8")
        trace = client.get(f"/api/traces/{inv_res['trace_id']}").json()
        kinds = [sp["kind"] for sp in trace["spans"]]
        assert "root" in kinds
        assert "llm" in kinds
        assert "tool" in kinds
        assert "evaluator" in kinds
        tool_span = next(sp for sp in trace["spans"] if sp["kind"] == "tool")
        assert tool_span["status"] == "error"
        assert "ToolExecutionError" in (tool_span["error_traceback"] or "")


def _mock_http(monkeypatch, handler):
    original = httpx.AsyncClient
    clients = []

    def factory(**kwargs):
        client = original(transport=httpx.MockTransport(handler), **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(httpx, "AsyncClient", factory)
    return clients


async def _chat(provider, stream=True, **kwargs):
    return await provider.chat(
        model="test", messages=kwargs.pop("messages", [{"role": "user", "content": "hi"}]),
        base_url=None, api_key="secret", params={}, stream=stream, timeout_ms=5000, **kwargs,
    )


@pytest.mark.parametrize(("payload", "error"), [
    ('data: {"choices":[{"delta":{"content":"hi"}}]}\n\n', "SSE stream truncated before completion"),
    ('data: {"error":{"message":"overload"}}\n\ndata: [DONE]\n\n', "overload"),
    ("data: not-json\n\ndata: [DONE]\n\n", "Invalid SSE JSON"),
])
def test_strict_sse(monkeypatch, payload, error):
    _mock_http(monkeypatch, lambda request: httpx.Response(200, text=payload))

    async def run():
        provider = OpenAICompatProvider()
        with pytest.raises(RuntimeError, match=error):
            await _chat(provider)
        await provider.aclose()

    asyncio.run(run())


def test_multiline_sse_finish_and_pool(monkeypatch):
    payload = ': keepalive\n\ndata: {"choices": [\ndata: {"delta":{"content":"a"},"finish_reason":"stop"}]}\n\n'
    clients = _mock_http(monkeypatch, lambda request: httpx.Response(200, text=payload))

    async def run():
        provider = OpenAICompatProvider()
        for _ in range(2):
            assert (await _chat(provider)).content == "a"
        await provider.aclose()
        assert len(clients) == 1 and clients[0].is_closed

    asyncio.run(run())


TOOLS = [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}]
MESSAGES = [
    {"role": "system", "content": "be concise"},
    {"role": "user", "content": "hi"},
    {"role": "assistant", "content": "", "tool_calls": [
        {"id": "t", "type": "function", "function": {"name": "lookup", "arguments": '{"id":1}'}}
    ]},
    {"role": "tool", "tool_call_id": "t", "content": "ok"},
]


def test_anthropic_protocol(monkeypatch):
    from backend.app.providers.anthropic import AnthropicProvider

    def handler(request):
        assert str(request.url) == "https://api.anthropic.com/v1/messages"
        assert request.headers["x-api-key"] == "secret"
        assert request.headers["anthropic-version"] == "2023-06-01"
        body = json.loads(request.content)
        assert body["system"] == "be concise"
        assert body["messages"][1]["content"][0]["input"] == {"id": 1}
        assert body["messages"][2]["content"][0]["tool_use_id"] == "t"
        assert body["tools"][0]["input_schema"] == {"type": "object"}
        tool = {"type": "tool_use", "id": "t2", "name": "lookup", "input": {}}
        if not body["stream"]:
            return httpx.Response(200, json={
                "content": [{"type": "text", "text": "ok"}, {**tool, "input": {"id": 2}}],
                "usage": {"input_tokens": 11, "output_tokens": 5}, "stop_reason": "tool_use",
            })
        events = [
            {"type": "message_start", "message": {"usage": {"input_tokens": 11, "output_tokens": 1}}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ok"}},
            {"type": "content_block_start", "index": 1, "content_block": tool},
            *[{"type": "content_block_delta", "index": 1, "delta": {
                "type": "input_json_delta", "partial_json": part}} for part in ('{"id":', '2}')],
            {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 5}},
            {"type": "message_stop"},
        ]
        return httpx.Response(200, text="".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events))

    clients = _mock_http(monkeypatch, handler)

    async def run():
        provider = AnthropicProvider()
        for stream in (True, False):
            result = await _chat(provider, stream, messages=MESSAGES, tools=TOOLS)
            assert result.content == "ok" and result.finish_reason == "tool_use"
            assert result.tool_calls[0].id == "t2"
            assert json.loads(result.tool_calls[0].arguments) == {"id": 2}
            assert (result.input_tokens, result.output_tokens) == (11, 5)
            assert (result.ttft_ms is not None) == stream
        await provider.aclose()
        assert len(clients) == 1 and clients[0].is_closed

    asyncio.run(run())


def test_ollama_protocol(monkeypatch):
    from backend.app.providers.ollama import OllamaProvider

    def handler(request):
        assert str(request.url) == "http://localhost:11434/api/chat"
        body = json.loads(request.content)
        assert body["messages"][2]["tool_calls"][0]["function"]["arguments"] == {"id": 1}
        assert body["messages"][3]["tool_name"] == "lookup" and body["tools"] == TOOLS
        msg = {"content": "ok", "tool_calls": [{"function": {"name": "lookup", "arguments": {"id": 2}}}]}
        usage = {"done": True, "prompt_eval_count": 10, "eval_count": 5, "eval_duration": 12500000}
        if not body["stream"]:
            return httpx.Response(200, json={"message": msg, **usage})
        return httpx.Response(200, text=json.dumps({"message": msg, "done": False}) + "\n" + json.dumps(usage))

    clients = _mock_http(monkeypatch, handler)

    async def run():
        provider = OllamaProvider()
        for stream in (True, False):
            result = await _chat(provider, stream, messages=MESSAGES, tools=TOOLS)
            assert result.content == "ok" and result.generation_ms == 12.5
            assert (result.input_tokens, result.output_tokens) == (10, 5)
            assert json.loads(result.tool_calls[0].arguments) == {"id": 2}
            assert (result.ttft_ms is not None) == stream
        await provider.aclose()
        assert len(clients) == 1 and clients[0].is_closed

    asyncio.run(run())


@pytest.mark.parametrize("reply", ["invalid", "{}", None])
def test_judge_errors_are_indeterminate(monkeypatch, reply):
    from types import SimpleNamespace
    from backend.app.providers import get_provider

    async def chat(**kwargs):
        if reply is None:
            raise RuntimeError("connection failed")
        return SimpleNamespace(content=reply, input_tokens=10, output_tokens=1)

    monkeypatch.setattr(get_provider("mock"), "chat", chat)
    verdict = asyncio.run(run_evaluator(
        EvaluatorSpec(type="llm_judge", rubric="check"), output_text="x", case_input="x",
        judge_spec=JudgeSpec(provider="mock"), tool_trace_summary="",
    ))
    assert not verdict.passed and verdict.score is None
    assert verdict.indeterminate and verdict.status == "error"
    rows = [
        {"target_id": "a", "case_id": "q", "status": "ok", "eval_passed": True,
         "evaluators": [{"type": "llm_judge", "score": 1.0}]},
        {"target_id": "b", "case_id": "q", "status": "ok", "eval_passed": False,
         "evaluators": [vars(verdict)]},
    ]
    agg = aggregate_target_metrics(rows[1:], 100)
    assert agg["avg_judge_score"] is None and agg["judge_error_count"] == 1
    item = compute_canary_diff(rows, [{"id": "a"}, {"id": "b"}])["comparisons"][0]["items"][0]
    assert item["indeterminate"] and item["verdict"] != "regressed"


def test_tool_call_evaluator():
    with pytest.raises(ValueError):
        EvaluatorSpec(type="tool_call")
    spec = EvaluatorSpec(
        type="tool_call", expected_tools=["a", "b"], forbid_extra_tools=True, max_calls=2,
        args_schema={"type": "object", "required": ["id"], "properties": {"id": {"const": 1}}},
    )

    def check(calls):
        return asyncio.run(run_evaluator(
            spec, output_text="", case_input="", judge_spec=None, tool_trace_summary="", tool_calls_made=calls,
        ))

    a, b = ({"name": name, "parsed_arguments": {"id": 1}} for name in ("a", "b"))
    assert check([a, b]).status == "passed"
    assert check([a]).status == "failed"
    assert not check([a, b, b]).passed
    assert not check([a, {**b, "parsed_arguments": {"id": 3}}]).passed
    spec.max_calls = None
    assert not check([a, b, {"name": "c"}]).passed


def test_repeats_analytics_and_diff():
    from backend.app.runner.metrics import compute_tag_breakdown, compute_tool_leaderboard, compute_cross_run_diff

    rows = [{"case_id": cid, "target_id": tid, "repeat_index": i, "tags": ["common"],
             "status": "ok", "eval_passed": not (tid == "b" and cid == "x" and i == 0),
             "e2e_ms": 100, "llm_ms": 80, "tool_ms": 20, "eval_ms": 50, "ttft_ms": 10}
            for tid in ("a", "b") for cid in ("x", "y") for i in range(2)]
    targets = [{"id": "a"}, {"id": "b"}]
    agg = aggregate_target_metrics(rows[4:], 200)
    assert (agg["pass_at_1"], agg["pass_at_k"], agg["flaky_case_count"]) == (0.75, 1.0, 1)
    assert (agg["e2e_p99_ms"], agg["ttft_p99_ms"]) == (100, 10)
    assert (agg["llm_time_ratio"], agg["tool_time_ratio"], agg["avg_eval_ms"]) == (0.8, 0.2, 50)
    one = aggregate_target_metrics(rows[4::2], 100)
    assert one["pass_at_1"] == one["pass_at_k"] == one["eval_pass_rate"] == 0.5
    assert one["flaky_case_count"] == 0
    diff = compute_canary_diff(rows, targets)
    item = diff["comparisons"][0]["items"][0]
    assert item["verdict"] == "regressed" and item["canary"]["flaky"]
    assert item["canary"]["pass_rate"] == 0.5 and item["canary"]["pass_count"] == 1
    tag = compute_tag_breakdown(rows, targets, diff)[0]
    assert tag["tag"] == "common"
    assert tag["targets"]["b"] == {"case_count": 2, "pass_rate": 0.75, "regressed_count": 1, "avg_judge_score": None}
    spans = [{"trace_id": "t", "kind": "tool", "name": "tool:" + name,
              "duration_ms": ms, "status": status} for name, ms, status in
             [("search", 10, "ok"), ("search", 20, "error"), ("other", 10, "ok")]]
    top = compute_tool_leaderboard(spans)[0]
    assert top["tool_name"] == "search" and top["max_calls_per_trace"] == 2
    assert top["error_rate"] == 0.5 and top["time_share_pct"] == 75 and top["p95_ms"] == 19.5
    base = {"id": "1", "targets": [{"id": "a", "system_prompt": "old", "params": {"temperature": 0}}]}
    head = {"id": "2", "targets": [{"id": "a", "system_prompt": "new", "params": {"api_key": "secret"}}]}
    cross = compute_cross_run_diff(base, rows[:4], "a", head, [{**r, "target_id": "a"} for r in rows[4:]], "a")
    assert cross["counts"]["regressed"] == 1 and cross["prompt_diff"]["changed"]
    assert "secret" not in json.dumps(cross) and cross["prompt_diff"]["head"]["system_prompt"] == "new"
    assert compute_cost_usd(1000000, 1000000, None, "claude-sonnet-4-20250514") == 18


def test_migration_and_atomic_result_rollback(tmp_path, monkeypatch):
    from backend.app import db

    monkeypatch.setenv("EVALS_DB_PATH", str(tmp_path / "legacy.db"))
    with db.get_conn() as conn:
        conn.executescript(db.SCHEMA_SQL)
        conn.execute("INSERT INTO suites VALUES ('s','s','','yaml','','{}','now','now')")
        conn.execute("""INSERT INTO runs (id, suite_id, suite_name, status, concurrency, total_tasks,
                        targets_json, created_at) VALUES ('r','s','s','running',1,1,'[]','now')""")
    db.init_db()
    db.init_db()
    assert db.get_run("r")["repeat_count"] == 1
    result = dict(id="id", run_id="r", target_id="a", case_id="q", target_role="baseline",
                  model="test", trace_id="t", status="ok", e2e_ms=10)
    with pytest.raises(KeyError):
        db.save_run_result_spans_and_increment(result, [{}])
    assert not db.list_run_results("r") and db.get_run("r")["completed_tasks"] == 0
    assert db.save_run_result_spans_and_increment(result, []) == 1
    assert db.list_run_results("r")[0]["tags"] == []


def test_tool_turn_limit_and_snapshot():
    from backend.app.runner.executor import RunManager

    spec, _ = parse_suite_document(SAMPLE_YAML_PATH.read_text(encoding="utf-8"))
    spec.defaults.max_tool_turns = 1
    result, spans = asyncio.run(RunManager()._run_single_case(
        run_id="test", spec=spec, case=spec.cases[0], target=spec.targets[0], api_key_overrides={},
    ))
    assert result["status"] == "error"
    assert result["error_message"] == "Reached max_tool_turns (1) without final response"
    assert not result["eval_passed"] and not result["evaluators"]
    assert result["tool_calls"][0]["name"] == "get_order_status"
    assert result["tool_ms"] > 0
    first = next(sp for sp in spans if sp["kind"] == "llm")
    assert [m["role"] for m in first["input"]["messages"]] == ["system", "user"]


def test_concurrency_warmup_and_evaluator_isolation(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from backend.app import db
    from backend.app.providers import get_provider
    from backend.app.runner.executor import RunManager

    monkeypatch.setenv("EVALS_DB_PATH", str(tmp_path / "timing.db"))
    raw = json.dumps({
        "name": "isolation", "defaults": {"concurrency": 1, "warmup": 1, "judge": {"provider": "mock"}},
        "targets": [{"id": tid, "provider": "mock", "model": tid, "api_key": "secret",
                     "system_prompt": "hide secret", "params": {"nested": {"api_key": "secret"}}}
                    for tid in ["a", "b"]],
        "cases": [{"id": cid, "input": "hello", "evaluators": [{"type": "llm_judge", "rubric": "ok"}]}
                  for cid in ["1", "2"]],
    })
    spec, fmt = parse_suite_document(raw)
    db.init_db()
    db.save_suite("s", spec.name, "", fmt, raw, spec.model_dump(mode="json"))

    async def run():
        calls = {"a": 0, "b": 0, "judge": 0}
        concurrent = asyncio.Event()
        all_inferred = asyncio.Event()

        async def chat(context_meta, **kwargs):
            tid = "judge" if context_meta.get("is_judge") else context_meta["target_id"]
            calls[tid] += 1
            if tid == "judge":
                await asyncio.wait_for(all_inferred.wait(), timeout=2)
                await asyncio.sleep(0.06)
            elif calls[tid] == 2:
                if calls["a"] == calls["b"] == 2:
                    concurrent.set()
                await asyncio.wait_for(concurrent.wait(), timeout=2)
            elif calls["a"] == calls["b"] == 3:
                all_inferred.set()
            return SimpleNamespace(content='{"score":1}', input_tokens=1, output_tokens=1, ttft_ms=0,
                                   generation_ms=None, token_source="provider", tool_calls=[], finish_reason="stop")

        monkeypatch.setattr(get_provider("mock"), "chat", chat)
        manager = RunManager()
        row = manager.start_run(suite_id="s", spec=spec)
        assert "secret" not in json.dumps(row["targets"])
        await manager.wait_for_run(row["id"])
        run = db.get_run(row["id"])
        assert run["status"] == "completed", run["error_message"]
        assert calls == {"a": 3, "b": 3, "judge": 4}
        assert run["completed_tasks"] == run["total_tasks"] == 4
        for target in run["summary"].values():
            assert target["eval_pass_rate"] == 1 and target["judge_error_count"] == 0
            assert target["wall_clock_ms"] < target["avg_eval_ms"]
        for result in db.list_run_results(row["id"]):
            assert result["eval_ms"] >= 50 and result["e2e_ms"] < result["eval_ms"]
            assert db.get_trace_detail(result["trace_id"])["total_duration_ms"] >= result["eval_ms"]

    asyncio.run(run())


def _completed(client, rid):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        run = client.get(f"/api/runs/{rid}").json()
        if run["status"] == "completed":
            return run
        assert run["status"] in ("pending", "running"), run.get("error_message")
        time.sleep(0.05)
    pytest.fail("run did not finish")


def test_api_repeat_cancel_export_compare_rerun(tmp_path, monkeypatch):
    from backend.app.runner import run_manager

    monkeypatch.setenv("EVALS_DB_PATH", str(tmp_path / "test.db"))
    with TestClient(app) as client:
        suite = client.get("/api/suites").json()[0]
        req = {"suite_id": suite["id"], "repeat": 2, "case_ids": ["order-refund-json"]}
        rid = client.post("/api/runs", json=req).json()["id"]
        queue = run_manager.subscribe(rid)
        cancel = client.post(f"/api/runs/{rid}/cancel")
        assert cancel.status_code == 200
        assert queue.get_nowait() == {"type": "cancelled", "run_id": rid}
        run_manager.unsubscribe(rid, queue)
        assert client.get(f"/api/runs/{rid}").json()["status"] == "cancelled"
        assert "cancelled" in client.get(f"/api/runs/{rid}/events").text

        rid = client.post("/api/runs", json=req).json()["id"]
        run = _completed(client, rid)
        assert run["repeat_count"] == 2 and run["completed_tasks"] == 4
        assert run["analytics"]["tool_leaderboard"][0]["call_count"] == 4
        assert {tag["tag"] for tag in run["analytics"]["tag_breakdown"]} == {"tool-use", "json-schema"}
        results = client.get(f"/api/runs/{rid}/results").json()
        assert {r["repeat_index"] for r in results} == {0, 1}
        assert all(r["case_id"] == "order-refund-json" for r in results)
        assert results[0]["tool_calls"][0]["parsed_arguments"]["order_id"] == "ORD-10086"
        assert results[0]["evaluators"][0]["type"] == "tool_call" and results[0]["evaluators"][0]["passed"]
        for fmt, suffix, mime in [("markdown", ".md", "text/markdown"), ("json", ".json", "application/json"),
                                  ("csv", ".csv", "text/csv")]:
            report = client.get(f"/api/runs/{rid}/export", params={"format": fmt})
            assert report.status_code == 200 and suffix in report.headers["content-disposition"]
            assert report.headers["content-type"].startswith(mime) and "order-refund-json" in report.text
            if fmt == "json":
                assert report.json()["results"] == results

        rerun = client.post(f"/api/runs/{rid}/rerun-regressed", json={"repeat": 1, "concurrency": 1, "label": "retry"})
        assert rerun.status_code == 200, rerun.text
        head = _completed(client, rerun.json()["id"])
        assert head["total_tasks"] == 2 and head["label"] == "retry" and head["parent_run_id"] == rid
        diff = client.get("/api/compare/cases", params={
            "base_run_id": rid, "base_target_id": "baseline-q8",
            "head_run_id": head["id"], "head_target_id": "canary-q4",
        }).json()
        assert diff["items"][0]["case_id"] == "order-refund-json" and "prompt_diff" in diff


def test_cli_gates(tmp_path, monkeypatch):
    import subprocess
    import sys

    path = tmp_path / "report.json"
    db_path = tmp_path / "untouched.db"
    monkeypatch.setenv("EVALS_DB_PATH", str(db_path))
    cmd = [sys.executable, "-m", "backend.cli", "run", str(SAMPLE_YAML_PATH), "--no-save-db",
           "--json-out", str(path), "--label", "ci", "--concurrency", "5", "--repeat", "1"]
    passed = subprocess.run([*cmd, "--targets", "baseline-q8", "--max-regressions", "0"],
                            capture_output=True, text=True, timeout=30)
    assert passed.returncode == 0, passed.stderr
    assert json.loads(path.read_text(encoding="utf-8"))["run"]["label"] == "ci"
    failed = subprocess.run([*cmd, "--max-regressions", "0", "--min-pass-rate", "1", "--max-p95-ms", "0"],
                            capture_output=True, text=True, timeout=30)
    assert failed.returncode == 2, failed.stderr
    assert all(flag in failed.stdout for flag in ("--max-regressions", "--min-pass-rate", "--max-p95-ms"))
    assert not db_path.exists()


@pytest.fixture
def studio(tmp_path, monkeypatch):
    monkeypatch.setenv("EVALS_DB_PATH", str(tmp_path / "studio.db"))
    with TestClient(app) as client:
        yield client


def test_templates_and_mock_runs(studio):
    assert studio.get("/api/health").json()["version"] == app.version == "1.0.0"
    templates = {item["id"]: item for item in studio.get("/api/templates").json()}
    assert {"prompt-drift-matrix", "rag-groundedness-suite", "sample-canary-suite"} <= templates.keys()
    for tid in ("prompt-drift-matrix", "rag-groundedness-suite"):
        item = templates[tid]
        response = studio.post("/api/suites/from-template", json={"template_id": tid})
        assert response.status_code == 200, response.text
        suite = response.json()
        assert item["case_count"] == suite["case_count"] and item["tags"]
        assert item["target_count"] == suite["target_count"]
        rid = studio.post("/api/runs", json={"suite_id": suite["id"]}).json()["id"]
        assert _completed(studio, rid)["completed_tasks"] == item["target_count"] * item["case_count"]
        results = studio.get(f"/api/runs/{rid}/results").json()
        assert all(row["status"] == "ok" for row in results), results
    invalid = studio.post("/api/suites/from-template", json={"template_id": "../examples/sample-canary-suite"})
    assert invalid.status_code == 404


def test_live_ingest_waterfall_filters_and_replace(studio):
    payload = {
        "trace_id": "t-live", "service_name": "store", "name": "lookup",
        "input_text": "Need a refund", "output_text": "yes", "tags": ["returns"],
        "metadata": {"order": 7}, "spans": [
            {"name": "plan", "model": "gpt-4o-mini", "start_ms": 5, "duration_ms": 10,
             "input_tokens": 1000, "output_tokens": 100, "ttft_ms": 3},
            {"name": "policy", "kind": "tool", "start_ms": 16, "end_ms": 40, "output": {"days": 7}},
        ],
    }
    response = studio.post("/api/traces/ingest", json=[payload, {"service_name": "other"}])
    assert response.json()["ingested"] == 2 and response.json()["trace_ids"][0] == "t-live"
    params = dict(source="live", service="store", model="gpt-4o-mini", status="ok", q="REFUND", min_e2e_ms=40)
    row, = studio.get("/api/traces", params=params).json()
    assert row["input_preview"] == payload["input_text"] and row["eval_passed"] is None
    assert row["tags"] == ["returns"] and row["cost_usd"] == pytest.approx(0.00021)
    assert studio.get("/api/traces", params={**params, "min_e2e_ms": 41}).json() == []
    assert studio.get("/api/traces", params={"source": "run"}).json() == []
    assert len(studio.get("/api/traces", params={"limit": 1}).json()) == 1
    detail = studio.get("/api/traces/t-live").json()
    assert detail["source"] == "live" and detail["live_trace"]["metadata"] == {"order": 7}
    assert detail["result"]["target_id"] == "store" and detail["result"]["case_id"] == "lookup"
    root, llm, tool = detail["spans"]
    assert root["kind"] == "root" and root["input_tokens"] == 1000
    assert llm["parent_span_id"] == tool["parent_span_id"] == root["id"]
    assert llm["end_ms"] == 15 and tool["duration_ms"] == 24 and detail["total_duration_ms"] == 40
    duplicate = [{"id": "duplicate", "name": "call"}] * 2
    assert studio.post("/api/traces/ingest", json={**payload, "spans": duplicate}).status_code == 422
    assert studio.get("/api/traces/t-live").json() == detail
    assert studio.post("/api/traces/ingest", json={"trace_id": "t-live", "e2e_ms": 42}).json() == {
        "ingested": 1, "trace_ids": ["t-live"],
    }
    root, = studio.get("/api/traces/t-live").json()["spans"]
    assert root["duration_ms"] == 42
    assert studio.delete("/api/traces/t-live").json()["deleted"]
    assert studio.delete("/api/traces/t-live").status_code == 404
    assert studio.get("/api/traces/t-live").status_code == 404


def test_demo_and_promote_live_then_run(studio):
    demo = studio.post("/api/traces/demo-ingest").json()
    assert demo["ingested"] == len(demo["trace_ids"]) == 3
    assert studio.get("/api/runs").json() == []
    incident, = studio.get("/api/traces", params={"status": "error", "q": "504"}).json()
    slow, = studio.get("/api/traces", params={"min_e2e_ms": 8000}).json()
    suite = studio.get("/api/suites").json()[0]
    req = {"suite_id": suite["id"], "case_id": "replay", "tags": ["production"]}
    promoted = studio.post(f"/api/traces/{incident['trace_id']}/promote-case", json={
        **req, "judge_rubric": "不能编造库存",
    }).json()
    case = promoted["added_case"]
    assert case["id"] == "replay" and "504" in case["mock_tools"][0]["mock_error"]
    assert case["evaluators"][0]["type"] == "llm_judge"
    response = studio.post(f"/api/traces/{slow['trace_id']}/promote-case", json=req)
    assert response.status_code == 200, response.text
    added = response.json()["added_case"]
    assert added["id"] != "replay" and "production" in added["tags"]
    assert added["mock_tools"][0]["mock_response"] == {"count": 1842}
    assert added["mock_tools"][0]["mock_latency_ms"] == 8310
    assert added["evaluators"][0]["schema"] == {"type": "object", "required": ["region", "paid_orders"]}
    saved = studio.get(f"/api/suites/{suite['id']}").json()
    assert len(parse_suite_document(saved["raw_content"])[0].cases) == suite["case_count"] + 2

    rid = studio.post("/api/runs", json={
        "suite_id": suite["id"], "case_ids": ["replay"], "target_ids": ["baseline-q8"],
    }).json()["id"]
    assert _completed(studio, rid)["completed_tasks"] == 1
    row, = studio.get("/api/traces", params={"source": "run"}).json()
    assert row["run_id"] == rid and row["service_name"] == suite["name"]
    assert row["input_preview"] == case["input"] and row["name"] == "baseline-q8 / replay"
    path = f"/api/traces/{row['trace_id']}"
    assert studio.delete(path).status_code == 404
    detail = studio.get(path).json()
    assert detail["source"] == "run" and detail["live_trace"] is None
    copy = studio.post(path + "/promote-case", json={**req, "include_mock_tools": False}).json()["added_case"]
    assert copy["input"] == case["input"] and copy["system"] and not copy["mock_tools"]


def test_promote_json_suite(studio):
    raw = json.dumps({"name": "demo", "targets": [{"id": "m", "model": "mock", "provider": "mock"}],
                      "cases": [{"id": "one", "input": "hi"}]})
    suite = studio.post("/api/suites", json={"raw_content": raw}).json()
    studio.post("/api/traces/ingest", json={"trace_id": "j", "input_text": "hi", "output_text": "{}"})
    response = studio.post("/api/traces/j/promote-case", json={"suite_id": suite["id"], "add_json_schema": False})
    saved = response.json()["suite"]
    assert saved["format"] == "json" and len(json.loads(saved["raw_content"])["cases"]) == 2
    assert not response.json()["added_case"]["evaluators"]


def test_arena_concurrent_diff_and_persistence(studio, monkeypatch):
    from types import SimpleNamespace
    from backend.app.providers import get_provider

    started = set()
    ready = asyncio.Event()

    async def chat(model, messages, **kwargs):
        assert messages[-1]["content"] == "compare"
        started.add(model)
        if len(started) == 2:
            ready.set()
        await asyncio.wait_for(ready.wait(), timeout=2)
        return SimpleNamespace(content=model, input_tokens=10, output_tokens=2, ttft_ms=1,
                               generation_ms=2, token_source="provider", tool_calls=[], finish_reason="stop")

    monkeypatch.setattr(get_provider("mock"), "chat", chat)
    payload = {
        "input": "compare", "evaluators": [{"type": "exact", "expected": "first"}],
        "variants": [{"id": "a", "model": "first", "system_prompt": "short",
                      "pricing": {"input_per_1m": 1, "output_per_1m": 5}},
                     {"id": "b", "model": "second"}],
    }
    response = studio.post("/api/playground/run", json=payload)
    assert response.status_code == 200, response.text
    first, second = response.json()["results"]
    assert first["evaluators"][0]["passed"] and not second["eval_passed"]
    assert first["cost_usd"] == pytest.approx(0.00002) and first["tps"] > 0
    assert first["ttft_ms"] == 1 and second["diff_lines"]
    detail = studio.get(f"/api/traces/{first['trace_id']}").json()
    assert detail["live_trace"]["system_prompt"] == "short"
    assert {s["kind"] for s in detail["spans"]} >= {"root", "llm", "evaluator"}
    unsaved = studio.post("/api/playground/run", json={**payload, "save_live_traces": False}).json()
    assert all(r["trace_id"] is None for r in unsaved["results"])
    assert len(studio.get("/api/traces", params={"service": "prompt-arena"}).json()) == 2
    assert studio.get("/api/runs").json() == []
    assert studio.post("/api/playground/run", json={**payload, "variants": []}).status_code == 422


def test_provider_diagnostics(studio, monkeypatch):
    from backend.app.providers import get_provider

    payload = {"provider": "mock", "model": "demo"}
    response = studio.post("/api/providers/test", json=payload)
    assert response.status_code == 200 and response.json()["ok"], response.text
    assert response.json()["latency_ms"] >= 0 and response.json()["error"] is None

    async def fail(messages, api_key, **kwargs):
        assert messages == [{"role": "user", "content": "Reply OK"}]
        raise RuntimeError(f"Invalid key: {api_key}")

    monkeypatch.setattr(get_provider("mock"), "chat", fail)
    failed = studio.post("/api/providers/test", json={**payload, "api_key": "secret"})
    assert failed.status_code == 200 and not failed.json()["ok"]
    assert "Invalid key" in failed.json()["error"] and "secret" not in failed.text
    invalid = studio.post("/api/providers/test", json={})
    assert invalid.status_code == 200 and invalid.json()["error"]


def test_sdk_nested_decorated_errors_and_ingest(studio):
    from sdk.evaltrace import EvalTraceClient

    sent = []
    client = EvalTraceClient(service_name="store", transport=sent.append)

    @client.traced(kind="tool")
    def lookup(sku):
        if not sku:
            raise ValueError("missing SKU")
        return {"stock": 4}

    with client.trace("purchase", input_text="stock?") as request:
        with client.span("decide", model="demo") as call:
            result = lookup("A")
            call.set_output(result)
        request.set_output(result)
        assert not sent
    with pytest.raises(ValueError, match="missing SKU"):
        with client.trace("failure"):
            lookup("")
    success, failed = sent
    root, llm, tool = success["spans"]
    assert llm["parent_span_id"] == root["id"] and tool["parent_span_id"] == llm["id"]
    assert tool["kind"] == "tool" and tool["name"] == "lookup" and tool["output"] == result
    assert 0 <= llm["start_ms"] <= tool["start_ms"] <= tool["end_ms"] <= llm["end_ms"] <= success["e2e_ms"]
    assert failed["status"] == "error" and "ValueError: missing SKU" in failed["spans"][-1]["error_traceback"]
    assert studio.post("/api/traces/ingest", json=sent).json()["ingested"] == 2
    assert studio.get(f"/api/traces/{success['trace_id']}").json()["result"]["output_text"] == success["output_text"]


def test_sdk_async_context_isolation():
    from sdk import EvalTraceClient

    sent = []
    client = EvalTraceClient(transport=sent.append)

    @client.traced(kind="tool")
    async def query(value):
        await asyncio.sleep(0)
        return value

    async def run():
        async with client.trace("parallel"):
            await asyncio.gather(query(1), query(2))

    asyncio.run(run())
    root, a, b = sent[0]["spans"]
    assert a["parent_span_id"] == b["parent_span_id"] == root["id"]
    assert [a["output"], b["output"]] == [1, 2]
