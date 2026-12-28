"""
FastAPI entrypoint for the LLM Evals, Load Testing & Tracing Observability Dashboard.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

import yaml
from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
from fastapi.staticfiles import StaticFiles

from . import db
from .providers import close_providers, get_provider
from .runner import run_manager
from .runner.metrics import compute_cost_usd, compute_cross_run_diff, export_run_report
from .schemas import (
    CaseSpec, CreateRunRequest, DefaultsSpec, IngestSpanSpec, IngestTraceRequest,
    PlaygroundRunRequest, PlaygroundVariantSpec, PromoteTraceRequest, ProviderTestRequest,
    SuiteSpec, SuiteUpsertRequest, TargetSpec, parse_suite_document, resolve_env_placeholders,
)

ROOT_DIR = Path(__file__).resolve().parents[2]
SAMPLE_SUITE_PATH = ROOT_DIR / "examples" / "sample-canary-suite.yaml"
FRONTEND_DIST_DIR = ROOT_DIR / "frontend" / "dist"


def seed_sample_suite_if_empty() -> dict[str, Any] | None:
    if db.list_suites():
        return None
    if not SAMPLE_SUITE_PATH.exists():
        return None
    raw = SAMPLE_SUITE_PATH.read_text(encoding="utf-8")
    spec, fmt = parse_suite_document(raw, fmt="yaml")
    return db.save_suite(
        suite_id=str(uuid.uuid4()),
        name=spec.name,
        description=spec.description,
        fmt=fmt,
        raw_content=raw,
        parsed=spec.model_dump(mode="json", by_alias=True),
    )


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    seed_sample_suite_if_empty()
    try:
        yield
    finally:
        await close_providers()


app = FastAPI(title="LLM Evals & Observability Dashboard", version="1.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok", "version": "1.0.0"}


# --- Suites API ---

@app.get("/api/suites")
def list_suites() -> list[dict[str, Any]]:
    return db.list_suites()


@app.post("/api/suites/validate")
def validate_suite(req: SuiteUpsertRequest) -> dict[str, Any]:
    try:
        spec, fmt = parse_suite_document(req.raw_content, fmt=req.format)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "valid": True,
        "format": fmt,
        "name": spec.name,
        "target_count": len(spec.targets),
        "case_count": len(spec.cases),
        "parsed": spec.model_dump(mode="json", by_alias=True),
    }


@app.post("/api/suites")
def create_suite(req: SuiteUpsertRequest) -> dict[str, Any]:
    try:
        spec, fmt = parse_suite_document(req.raw_content, fmt=req.format)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return db.save_suite(
        suite_id=str(uuid.uuid4()),
        name=spec.name,
        description=spec.description,
        fmt=fmt,
        raw_content=req.raw_content,
        parsed=spec.model_dump(mode="json", by_alias=True),
    )


def _templates() -> dict[str, Path]:
    directory = SAMPLE_SUITE_PATH.parent
    return {path.stem: path for path in sorted(directory.glob("*.yaml"))
            if path.is_file() and not path.is_symlink()}


@app.get("/api/templates")
def list_templates() -> list[dict[str, Any]]:
    items = []
    for template_id, path in _templates().items():
        spec, _ = parse_suite_document(path.read_text(encoding="utf-8"), fmt="yaml")
        items.append({
            "id": template_id, "name": spec.name, "description": spec.description,
            "target_count": len(spec.targets), "case_count": len(spec.cases),
            "tags": sorted({tag for case in spec.cases for tag in case.tags}),
        })
    return items


@app.post("/api/suites/from-template")
def suite_from_template(template_id: str = Body(embed=True)) -> dict[str, Any]:
    path = _templates().get(template_id)
    if path is None:
        raise HTTPException(status_code=404, detail="Template not found")
    return create_suite(SuiteUpsertRequest(raw_content=path.read_text(encoding="utf-8"), format="yaml"))


@app.post("/api/suites/seed-sample")
def seed_sample_suite() -> dict[str, Any]:
    if not SAMPLE_SUITE_PATH.exists():
        raise HTTPException(status_code=404, detail="Sample suite file not found")
    raw = SAMPLE_SUITE_PATH.read_text(encoding="utf-8")
    spec, fmt = parse_suite_document(raw, fmt="yaml")
    return db.save_suite(
        suite_id=str(uuid.uuid4()),
        name=spec.name,
        description=spec.description,
        fmt=fmt,
        raw_content=raw,
        parsed=spec.model_dump(mode="json", by_alias=True),
    )


@app.get("/api/suites/{suite_id}")
def get_suite(suite_id: str) -> dict[str, Any]:
    suite = db.get_suite(suite_id)
    if not suite:
        raise HTTPException(status_code=404, detail="Suite not found")
    return suite


@app.put("/api/suites/{suite_id}")
def update_suite(suite_id: str, req: SuiteUpsertRequest) -> dict[str, Any]:
    if not db.get_suite(suite_id):
        raise HTTPException(status_code=404, detail="Suite not found")
    try:
        spec, fmt = parse_suite_document(req.raw_content, fmt=req.format)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return db.save_suite(
        suite_id=suite_id,
        name=spec.name,
        description=spec.description,
        fmt=fmt,
        raw_content=req.raw_content,
        parsed=spec.model_dump(mode="json", by_alias=True),
    )


@app.delete("/api/suites/{suite_id}")
def delete_suite(suite_id: str) -> dict[str, bool]:
    if not db.delete_suite(suite_id):
        raise HTTPException(status_code=404, detail="Suite not found")
    return {"deleted": True}


# --- Runs & SSE API ---

@app.get("/api/runs")
def list_runs(suite_id: str | None = Query(default=None), limit: int = Query(default=50, ge=1, le=200)) -> list[dict[str, Any]]:
    return db.list_runs(suite_id=suite_id, limit=limit)


@app.post("/api/runs")
async def create_run(req: CreateRunRequest) -> dict[str, Any]:
    suite = db.get_suite(req.suite_id)
    if not suite:
        raise HTTPException(status_code=404, detail="Suite not found")
    try:
        spec = SuiteSpec.model_validate(suite["parsed"])
        return run_manager.start_run(
            suite_id=suite["id"],
            spec=spec,
            label=req.label,
            concurrency_override=req.concurrency,
            target_ids=req.target_ids,
            repeat=req.repeat,
            case_ids=req.case_ids,
            parent_run_id=req.parent_run_id,
            api_key_overrides=req.api_key_overrides,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/api/runs/{run_id}")
def get_run(run_id: str) -> dict[str, Any]:
    run = db.get_run(run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    return run


@app.delete("/api/runs/{run_id}")
def delete_run(run_id: str) -> dict[str, bool]:
    if not db.delete_run(run_id):
        raise HTTPException(status_code=404, detail="Run not found")
    return {"deleted": True}


@app.get("/api/runs/{run_id}/results")
def get_run_results(run_id: str) -> list[dict[str, Any]]:
    if not db.get_run(run_id):
        raise HTTPException(status_code=404, detail="Run not found")
    return db.list_run_results(run_id)


@app.get("/api/runs/{run_id}/diff")
def get_run_diff(run_id: str) -> dict[str, Any]:
    run = db.get_run(run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    return run.get("diff") or {"baseline_id": None, "comparisons": []}


@app.post("/api/runs/{run_id}/cancel")
async def cancel_run(run_id: str) -> dict[str, Any]:
    get_run(run_id)
    if not run_manager.cancel_run(run_id):
        raise HTTPException(status_code=409, detail="Run is not active")
    return {"run_id": run_id, "status": "cancelled", "cancelled": True}


class RerunRequest(BaseModel):
    repeat: int | None = Field(default=None, ge=1, le=20)
    concurrency: int | None = Field(default=None, ge=1, le=64)
    label: str | None = None


@app.post("/api/runs/{run_id}/rerun-regressed")
async def rerun_regressed(run_id: str, req: RerunRequest | None = None) -> dict[str, Any]:
    run = get_run(run_id)
    req = req or RerunRequest()
    case_ids = {
        item["case_id"]
        for comparison in (run.get("diff") or {}).get("comparisons", [])
        for item in comparison["items"] if item["verdict"] == "regressed"
    }
    case_ids.update(row["case_id"] for row in db.list_run_results(run_id)
                    if not row["eval_passed"] or row["status"] != "ok")
    if not case_ids:
        raise HTTPException(status_code=422, detail="No regressed or failed cases")
    return await create_run(CreateRunRequest(
        suite_id=run["suite_id"], label=req.label or f"Rerun {run_id}",
        concurrency=req.concurrency or run["concurrency"], repeat=req.repeat or run["repeat_count"],
        target_ids=[t["id"] for t in run["targets"]], case_ids=sorted(case_ids), parent_run_id=run_id,
    ))


@app.get("/api/runs/{run_id}/export")
def export_run(run_id: str, format: Literal["markdown", "json", "csv"] = "markdown") -> Response:
    run = get_run(run_id)
    content, media_type, filename = export_run_report(run, db.list_run_results(run_id), format)
    return Response(content, media_type=media_type, headers={
        "Content-Disposition": f'attachment; filename="{filename}"',
    })


@app.get("/api/compare/cases")
def compare_cases(base_run_id: str, base_target_id: str, head_run_id: str, head_target_id: str) -> dict[str, Any]:
    base, head = get_run(base_run_id), get_run(head_run_id)
    try:
        return compute_cross_run_diff(
            base, db.list_run_results(base_run_id), base_target_id,
            head, db.list_run_results(head_run_id), head_target_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/runs/{run_id}/events")
async def stream_run_events(run_id: str) -> StreamingResponse:
    run = db.get_run(run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")

    async def _gen():
        queue = run_manager.subscribe(run_id)
        try:
            # Emit current snapshot immediately
            current = db.get_run(run_id)
            yield f"data: {json.dumps({'type': 'snapshot', 'run': current}, ensure_ascii=False)}\n\n"
            if current and current["status"] in ("completed", "failed", "cancelled"):
                return

            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
                    if event.get("type") in ("completed", "failed", "cancelled"):
                        break
                except asyncio.TimeoutError:
                    latest = db.get_run(run_id)
                    if latest and latest["status"] in ("completed", "failed", "cancelled"):
                        yield f"data: {json.dumps({'type': latest['status'], 'run_id': run_id}, ensure_ascii=False)}\n\n"
                        break
                    yield ": keepalive\n\n"
        finally:
            run_manager.unsubscribe(run_id, queue)

    return StreamingResponse(_gen(), media_type="text/event-stream")


# --- Traces & Historical Comparison ---

@app.get("/api/traces/{trace_id}")
def get_trace(trace_id: str) -> dict[str, Any]:
    trace = db.get_trace_detail(trace_id)
    if not trace:
        raise HTTPException(status_code=404, detail="Trace not found")
    return trace


@app.get("/api/compare")
def compare_runs(run_ids: str = Query(..., description="Comma-separated run IDs")) -> dict[str, Any]:
    ids = [rid.strip() for rid in run_ids.split(",") if rid.strip()]
    if not ids:
        raise HTTPException(status_code=422, detail="run_ids is required")
    rows = []
    for rid in ids:
        run = db.get_run(rid)
        if run:
            rows.append(
                {
                    "id": run["id"],
                    "suite_name": run["suite_name"],
                    "label": run["label"],
                    "status": run["status"],
                    "concurrency": run["concurrency"],
                    "created_at": run["created_at"],
                    "summary": run["summary"] or {},
                }
            )
    return {"runs": rows}


@app.get("/api/traces")
def list_traces(
    source: Literal["all", "live", "run"] = "all", service: str | None = None,
    status: str | None = None, model: str | None = None, q: str | None = None,
    min_e2e_ms: float | None = None, limit: int = Query(default=100, ge=1),
) -> list[dict[str, Any]]:
    return db.list_traces(source, service, status, model, q, min_e2e_ms, limit)


def _as_text(value: Any) -> str | None:
    if value is None or isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def _ingest_trace(req: IngestTraceRequest) -> str:
    trace = req.model_dump(exclude={"spans"})
    trace["trace_id"] = req.trace_id or str(uuid.uuid4())
    spans = [span.model_dump() for span in req.spans]
    roots = [span for span in spans if span["kind"] == "root"]
    if len(roots) > 1:
        raise HTTPException(422, "A trace must have a single root")
    if not roots:
        spans.insert(0, IngestSpanSpec(
            kind="root", name=req.name, status="ok" if req.status == "ok" else "error",
            input=req.input_text, output=req.output_text, error_message=req.error_message,
        ).model_dump())
    root = roots[0] if roots else spans[0]
    root["id"] = root["id"] or str(uuid.uuid4())
    root["parent_span_id"] = None
    for span in spans:
        span["id"] = span["id"] or str(uuid.uuid4())
        if span is not root and not span["parent_span_id"]:
            span["parent_span_id"] = root["id"]
        start = span["start_ms"]
        if span["end_ms"] is None:
            span["end_ms"] = start + (span["duration_ms"] or 0)
        if span["end_ms"] < start:
            raise HTTPException(422, "Span end_ms precedes start_ms")
        span["duration_ms"] = span["end_ms"] - start

    end = max(span["end_ms"] for span in spans)
    if req.e2e_ms is None:
        trace["e2e_ms"] = end
    root["end_ms"] = max(end, trace["e2e_ms"])
    root["duration_ms"] = root["end_ms"] - root["start_ms"]
    calls = sorted((s for s in spans if s["kind"] == "llm"), key=lambda s: s["start_ms"])
    trace["model"] = req.model or next((s["model"] for s in calls if s["model"]), root["model"] or "")
    if req.ttft_ms is None:
        trace["ttft_ms"] = next((s["ttft_ms"] for s in calls if s["ttft_ms"] is not None), root["ttft_ms"])
    for key in ("input_tokens", "output_tokens"):
        if trace[key] is None:
            trace[key] = sum(s[key] for s in calls) or root[key]
        root[key] = trace[key]
    if req.cost_usd is None:
        if calls and all(sum(s[k] for s in calls) == trace[k] for k in ("input_tokens", "output_tokens")):
            trace["cost_usd"] = sum(
                compute_cost_usd(s["input_tokens"], s["output_tokens"], None, s["model"] or trace["model"])
                for s in calls
            )
        else:
            trace["cost_usd"] = compute_cost_usd(
                trace["input_tokens"], trace["output_tokens"], None, trace["model"]
            )
    for field in ("input", "output"):
        if trace[field + "_text"] is None:
            trace[field + "_text"] = _as_text(root[field])
    root.update(model=trace["model"], ttft_ms=trace["ttft_ms"])
    try:
        db.save_live_trace(trace, spans)
    except sqlite3.IntegrityError as exc:
        raise HTTPException(422, "Span IDs must be unique") from exc
    return trace["trace_id"]


@app.post("/api/traces/ingest")
def ingest_traces(req: IngestTraceRequest | list[IngestTraceRequest]) -> dict[str, Any]:
    ids = [_ingest_trace(item) for item in (req if isinstance(req, list) else [req])]
    return {"ingested": len(ids), "trace_ids": ids}


@app.delete("/api/traces/{trace_id}")
def delete_trace(trace_id: str) -> dict[str, bool]:
    if not db.delete_live_trace(trace_id):
        raise HTTPException(404, "Live trace not found")
    return {"deleted": True}


@app.post("/api/traces/demo-ingest")
def demo_ingest() -> dict[str, Any]:
    return ingest_traces([
        IngestTraceRequest(
            service_name="support-agent", name="rag.answer", model="gpt-4o-mini",
            system_prompt="只依据知识库回答，注明文档编号。", input_text="未拆封的耳机可以退货吗？",
            output_text="签收后 7 天内，未拆封的耳机可申请退货。[KB-42]", tags=["rag", "support"],
            spans=[
                IngestSpanSpec(name="rewrite_query", duration_ms=162, ttft_ms=58,
                               input_tokens=83, output_tokens=12, output="耳机 未拆封 退货时限"),
                IngestSpanSpec(name="retrieve_docs", kind="tool", start_ms=166, duration_ms=94,
                               input={"query": "耳机 未拆封 退货时限"},
                               output=[{"id": "KB-42", "text": "耳机未拆封可在签收后七天内退货。"}]),
                IngestSpanSpec(name="answer_with_citations", start_ms=270, duration_ms=498,
                               ttft_ms=99, input_tokens=412, output_tokens=37),
            ],
        ),
        IngestTraceRequest(
            service_name="analytics-agent", name="sql.report", model="gpt-4o",
            system_prompt="根据 SQL 结果生成日报。", input_text="昨天华东区的支付订单有多少？",
            output_text='{"region":"华东","paid_orders":1842}', tags=["sql", "slow"],
            spans=[
                IngestSpanSpec(name="plan_query", duration_ms=346, input_tokens=260, output_tokens=64),
                IngestSpanSpec(name="execute_sql", kind="tool", start_ms=350, duration_ms=8310,
                               input={"sql": "SELECT count(*) FROM payments WHERE region='华东' AND paid_at::date=current_date-1"},
                               output={"count": 1842}, metadata={"plan": "Seq Scan", "rows_examined": 2810031}),
                IngestSpanSpec(name="format_result", start_ms=8670, duration_ms=289,
                               input_tokens=157, output_tokens=19),
            ],
        ),
        IngestTraceRequest(
            service_name="shopping-agent", name="inventory.check", model="gpt-4o-mini",
            status="error", error_message="库存工具返回 504，回答却声称有货",
            system_prompt="只能使用实时库存，查询失败时请提示用户稍后重试。",
            input_text="SKU-802 蓝色款有货吗？", output_text="蓝色款还有 12 件，可以下单。",
            tags=["inventory", "hallucination", "incident"],
            spans=[
                IngestSpanSpec(name="select_tool", duration_ms=215, input_tokens=189, output_tokens=23),
                IngestSpanSpec(name="check_inventory", kind="tool", status="error", start_ms=220,
                               duration_ms=3000, input={"sku": "SKU-802", "color": "blue"},
                               error_message="HTTP 504 Gateway Timeout", metadata={"http_status": 504}),
                IngestSpanSpec(name="answer", start_ms=3223, duration_ms=312, input_tokens=228,
                               output_tokens=19, output="蓝色款还有 12 件，可以下单。"),
                IngestSpanSpec(name="groundedness", kind="evaluator", start_ms=3535, duration_ms=52,
                               status="error", error_message="库存数量缺少工具返回值支持"),
            ],
        ),
    ])


def _trace_prompt(trace: dict[str, Any]) -> tuple[str | None, str | None]:
    live = trace["live_trace"] or {}
    system, prompt = live.get("system_prompt"), live.get("input_text")
    for span in trace["spans"]:
        data = span["input"]
        if span["kind"] != "llm" or not isinstance(data, dict):
            continue
        messages = data.get("messages")
        if not isinstance(messages, list):
            continue
        for message in messages:
            if isinstance(message, dict) and message.get("role") == "system":
                system = system or _as_text(message.get("content"))
        for message in reversed(messages):
            if isinstance(message, dict) and message.get("role") == "user":
                prompt = prompt or _as_text(message.get("content"))
                break
        break
    return system, prompt


@app.post("/api/traces/{trace_id}/promote-case")
def promote_trace(trace_id: str, req: PromoteTraceRequest) -> dict[str, Any]:
    trace = get_trace(trace_id)
    suite = get_suite(req.suite_id)
    system, prompt = _trace_prompt(trace)
    if not prompt:
        raise HTTPException(422, "Trace has no recorded input")
    parsed = suite["parsed"]
    used = {case["id"] for case in parsed["cases"]}
    base = req.case_id or f"trace-{trace_id}"[:128]
    case_id = base
    index = 2
    while case_id in used:
        suffix = f"-{index}"
        case_id = base[:128 - len(suffix)] + suffix
        index += 1

    tools = []
    if req.include_mock_tools:
        for span in trace["spans"]:
            if span["kind"] != "tool":
                continue
            tools.append({
                "name": span["name"].removeprefix("tool:").strip(),
                "mock_response": span["output"],
                "mock_latency_ms": min(30000, max(0, round(span["duration_ms"]))),
                "mock_error": span["error_message"] or ("Tool failed" if span["status"] == "error" else None),
            })
    evaluators = []
    if req.add_json_schema:
        try:
            output = json.loads(trace["result"]["output_text"] or "")
        except ValueError:
            output = None
        if isinstance(output, dict):
            evaluators.append({"type": "json_schema", "schema": {"type": "object", "required": list(output)}})
    if req.judge_rubric:
        evaluators.append({"type": "llm_judge", "rubric": req.judge_rubric})
    case = {
        "id": case_id, "input": prompt, "system": system, "mock_tools": tools,
        "tags": list(dict.fromkeys([*trace["result"]["tags"], *req.tags])), "evaluators": evaluators,
    }
    parsed["cases"].append(case)
    try:
        spec = SuiteSpec.model_validate(parsed)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    document = spec.model_dump(mode="json", by_alias=True, exclude_defaults=True)
    if suite["format"] == "json":
        raw = json.dumps(document, ensure_ascii=False, indent=2)
    else:
        raw = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
    updated = update_suite(req.suite_id, SuiteUpsertRequest(raw_content=raw, format=suite["format"]))
    return {"suite": updated, "added_case": updated["parsed"]["cases"][-1]}


# --- Prompt Arena & provider diagnostics ---

def _target(settings: PlaygroundVariantSpec | ProviderTestRequest) -> TargetSpec:
    data = settings.model_dump(exclude={"label", "timeout_ms"}, exclude_none=True)
    data.setdefault("id", "probe")
    # A custom endpoint must opt in to using environment credentials.
    if settings.base_url and not settings.api_key_env:
        data["api_key_env"] = None
    return TargetSpec.model_validate(data)


async def _run_variant(req: PlaygroundRunRequest, variant: PlaygroundVariantSpec) -> dict[str, Any]:
    target = _target(variant)
    case = CaseSpec(id="playground", input=req.input, evaluators=req.evaluators)
    spec = SuiteSpec(
        name="prompt-arena", targets=[target], cases=[case],
        defaults=DefaultsSpec(stream=req.stream, timeout_ms=req.timeout_ms, judge=req.judge),
    )
    result, spans = await run_manager._run_single_case(
        run_id=str(uuid.uuid4()), spec=spec, target=target, case=case, api_key_overrides={},
    )
    metrics = {key: result.get(key) for key in (
        "status", "output_text", "error_message", "ttft_ms", "e2e_ms", "tps", "input_tokens",
        "output_tokens", "cost_usd", "evaluators", "eval_passed", "eval_score",
    )}
    trace_id = None
    if req.save_live_traces:
        trace_id = result["trace_id"]
        trace = {
            **metrics, "trace_id": trace_id, "service_name": "prompt-arena",
            "name": variant.label or variant.id, "model": target.model,
            "system_prompt": target.system_prompt, "input_text": req.input,
            "tags": ["playground", target.provider], "metadata": {"variant_id": variant.id},
        }
        await asyncio.to_thread(db.save_live_trace, trace, spans)
    return {
        **metrics, "id": variant.id, "label": variant.label or variant.id,
        "provider": target.provider, "model": target.model, "trace_id": trace_id,
    }


@app.post("/api/playground/run")
async def playground_run(req: PlaygroundRunRequest) -> dict[str, Any]:
    from .runner.metrics import compute_line_diff

    results = await asyncio.gather(*(_run_variant(req, variant) for variant in req.variants))
    baseline = results[0]["output_text"] or ""
    for result in results:
        result["diff_lines"] = compute_line_diff(baseline, result["output_text"] or "")
    return {"baseline_id": req.variants[0].id, "results": results}


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError) -> Response:
    if request.url.path != "/api/providers/test":
        return await request_validation_exception_handler(request, exc)
    body = exc.body if isinstance(exc.body, dict) else {}
    error = "; ".join(f"{item['loc'][-1]}: {item['msg']}" for item in exc.errors())
    return JSONResponse({
        "ok": False, "latency_ms": 0, "ttft_ms": None, "model": body.get("model"),
        "provider": body.get("provider"), "preview": "", "error": error,
    })


@app.post("/api/providers/test")
async def test_provider(req: ProviderTestRequest) -> dict[str, Any]:
    start = time.perf_counter()
    info = {"ok": False, "provider": req.provider, "model": req.model,
            "preview": "", "ttft_ms": None, "error": None}
    key = None
    try:
        target = _target(req)
        key = resolve_env_placeholders(target.api_key) or os.getenv(target.api_key_env or "")
        reply = await asyncio.wait_for(
            get_provider(target.provider).chat(
                model=target.model, messages=[{"role": "user", "content": "Reply OK"}],
                base_url=resolve_env_placeholders(target.base_url), api_key=key,
                params={"max_tokens": 8}, stream=True, timeout_ms=req.timeout_ms,
                context_meta={"target_id": "probe", "case_id": "probe", "mock_profile": "baseline"},
            ),
            timeout=req.timeout_ms / 1000,
        )
        info.update(ok=True, preview=(reply.content or "")[:200], ttft_ms=reply.ttft_ms)
    except asyncio.TimeoutError:
        info["error"] = f"Request timed out after {req.timeout_ms} ms"
    except Exception as exc:
        error = str(exc) or type(exc).__name__
        info["error"] = error.replace(key, "***") if key else error
    info["latency_ms"] = round((time.perf_counter() - start) * 1000, 2)
    return info


if FRONTEND_DIST_DIR.exists():
    app.mount("/", StaticFiles(directory=str(FRONTEND_DIST_DIR), html=True), name="frontend")
