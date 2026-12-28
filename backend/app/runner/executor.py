"""
Concurrent benchmark runner, multi-turn Agent tool loop, Span tracer, and SSE broadcaster.
"""

from __future__ import annotations

import asyncio
import copy
from urllib.parse import urlsplit, urlunsplit
import json
import time
import traceback
import uuid
from typing import Any

from .. import db
from ..evaluators import run_evaluator
from ..providers import get_provider
from ..schemas import CaseSpec, MockToolSpec, SuiteSpec, TargetSpec, resolve_env_placeholders
from .metrics import (
    aggregate_target_metrics, compute_canary_diff, compute_cost_usd, compute_tag_breakdown,
    compute_tool_leaderboard, compute_tps, redact_snapshot,
)


class SpanRecorder:
    """Collects monotonic-clock relative spans for a single trace."""

    def __init__(self, trace_id: str, run_id: str) -> None:
        self.trace_id = trace_id
        self.run_id = run_id
        self.t0 = time.perf_counter()
        self.spans: list[dict[str, Any]] = []

    def now_ms(self) -> float:
        return round((time.perf_counter() - self.t0) * 1000.0, 2)

    def add_span(
        self,
        *,
        span_id: str | None = None,
        parent_span_id: str | None,
        name: str,
        kind: str,
        status: str,
        start_ms: float,
        end_ms: float,
        input_tokens: int = 0,
        output_tokens: int = 0,
        ttft_ms: float | None = None,
        model: str | None = None,
        input_data: Any = None,
        output_data: Any = None,
        error_message: str | None = None,
        error_traceback: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        sp = {
            "id": span_id or str(uuid.uuid4()),
            "trace_id": self.trace_id,
            "run_id": self.run_id,
            "parent_span_id": parent_span_id,
            "name": name,
            "kind": kind,
            "status": status,
            "start_ms": round(start_ms, 2),
            "end_ms": round(max(end_ms, start_ms), 2),
            "duration_ms": round(max(0.0, end_ms - start_ms), 2),
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "ttft_ms": round(ttft_ms, 2) if ttft_ms is not None else None,
            "model": model,
            "input": input_data,
            "output": output_data,
            "error_message": error_message,
            "error_traceback": error_traceback,
            "metadata": metadata or {},
        }
        self.spans.append(sp)
        return sp


def _build_initial_messages(target: TargetSpec, case: CaseSpec) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    sys_parts = [p for p in [target.system_prompt, case.system] if p]
    if sys_parts:
        messages.append({"role": "system", "content": "\n\n".join(sys_parts)})
    if case.messages:
        messages.extend(case.messages)
    elif case.input:
        messages.append({"role": "user", "content": case.input})
    return messages


def _to_openai_tools(mock_tools: list[MockToolSpec]) -> list[dict[str, Any]] | None:
    if not mock_tools:
        return None
    return [
        {
            "type": "function",
            "function": {
                "name": t.name,
                "description": t.description or f"Tool {t.name}",
                "parameters": t.parameters,
            },
        }
        for t in mock_tools
    ]


def _resolve_target_api_key(target: TargetSpec, overrides: dict[str, str]) -> str | None:
    if overrides.get(target.id):
        return overrides[target.id]
    if target.api_key:
        return resolve_env_placeholders(target.api_key)
    if target.api_key_env:
        return resolve_env_placeholders(f"${{{target.api_key_env}}}")
    return None


def _target_snapshot(target: TargetSpec, overrides: dict[str, str]) -> dict[str, Any]:
    url = resolve_env_placeholders(target.base_url)
    if url:
        parts = urlsplit(url)
        url = urlunsplit((parts.scheme, parts.netloc.rsplit("@", 1)[-1], parts.path, "", ""))
    secrets = (_resolve_target_api_key(target, overrides), resolve_env_placeholders(target.api_key))
    return {
        "id": target.id, "role": target.role, "provider": target.provider, "model": target.model,
        "base_url": redact_snapshot(url, secrets),
        "system_prompt": redact_snapshot(target.system_prompt, secrets),
        "params": redact_snapshot(target.params, secrets),
    }


class RunManager:
    def __init__(self) -> None:
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._subscribers: dict[str, list[asyncio.Queue[dict[str, Any]]]] = {}

    def subscribe(self, run_id: str) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
        self._subscribers.setdefault(run_id, []).append(q)
        return q

    def unsubscribe(self, run_id: str, q: asyncio.Queue[dict[str, Any]]) -> None:
        subs = self._subscribers.get(run_id)
        if subs and q in subs:
            subs.remove(q)
            if not subs:
                self._subscribers.pop(run_id, None)

    def _broadcast(self, run_id: str, event: dict[str, Any]) -> None:
        for q in list(self._subscribers.get(run_id, [])):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                q.get_nowait()
                q.put_nowait(event)

    def cancel_run(self, run_id: str) -> bool:
        task = self._tasks.get(run_id)
        if not task or task.done() or task.cancelling():
            return False
        task.cancel()
        db.update_run_status(run_id, "cancelled", finished_at=db.utc_now_iso())
        self._broadcast(run_id, {"type": "cancelled", "run_id": run_id})
        return True

    async def wait_for_run(self, run_id: str) -> None:
        task = self._tasks.get(run_id)
        if task:
            await task

    def start_run(
        self,
        *,
        suite_id: str,
        spec: SuiteSpec,
        label: str = "",
        concurrency_override: int | None = None,
        target_ids: list[str] | None = None,
        api_key_overrides: dict[str, str] | None = None,
        repeat: int | None = None,
        case_ids: list[str] | None = None,
        parent_run_id: str | None = None,
    ) -> dict[str, Any]:
        targets = spec.targets
        if target_ids:
            selected = [t for t in spec.targets if t.id in target_ids]
            if not selected:
                raise ValueError("未匹配到任何有效的 target_ids")
            targets = selected

        if case_ids is not None:
            selected_cases = [case for case in spec.cases if case.id in case_ids]
            if not selected_cases:
                raise ValueError("未匹配到任何有效的 case_ids")
            spec = spec.model_copy(update={"cases": selected_cases})

        concurrency = concurrency_override or spec.defaults.concurrency
        repeat = repeat if repeat is not None else spec.defaults.repeat
        if not 1 <= repeat <= 20:
            raise ValueError("repeat must be between 1 and 20")
        run_id = str(uuid.uuid4())
        total_tasks = len(targets) * len(spec.cases) * repeat
        targets_meta = [_target_snapshot(t, api_key_overrides or {}) for t in targets]

        run_row = db.create_run(
            run_id=run_id,
            suite_id=suite_id,
            suite_name=spec.name,
            label=label,
            concurrency=concurrency,
            total_tasks=total_tasks,
            targets=targets_meta,
            repeat_count=repeat,
            parent_run_id=parent_run_id,
        )

        task = asyncio.create_task(
            self._execute_run(
                run_id=run_id,
                spec=spec,
                targets=targets,
                repeat=repeat,
                concurrency=concurrency,
                api_key_overrides=api_key_overrides or {},
            )
        )
        self._tasks[run_id] = task
        task.add_done_callback(lambda _t: self._tasks.pop(run_id, None))
        return run_row

    async def _execute_run(
        self,
        *,
        run_id: str,
        spec: SuiteSpec,
        targets: list[TargetSpec],
        repeat: int,
        concurrency: int,
        api_key_overrides: dict[str, str],
    ) -> None:
        started_iso = db.utc_now_iso()
        db.update_run_status(run_id, "running", started_at=started_iso)
        self._broadcast(run_id, {"type": "started", "run_id": run_id, "started_at": started_iso})

        slots = {t.id: asyncio.Semaphore(concurrency) for t in targets}
        windows: dict[str, list[float]] = {t.id: [] for t in targets}
        collected_results: list[dict[str, Any]] = []
        total_tasks = len(targets) * len(spec.cases) * repeat
        progress = 0

        async def _worker(target: TargetSpec, case: CaseSpec, index: int) -> None:
            nonlocal progress
            result, all_spans = await self._run_single_case(
                run_id=run_id, spec=spec, target=target, case=case,
                api_key_overrides=api_key_overrides, repeat_index=index,
                semaphore=slots[target.id], window=windows[target.id],
            )
            completed = await asyncio.to_thread(db.save_run_result_spans_and_increment, result, all_spans)
            collected_results.append(result)
            # SQLite commits are ordered, thread callbacks may arrive out of order.
            progress = max(progress, completed)
            self._broadcast(run_id, {
                "type": "progress", "run_id": run_id, "completed_tasks": progress,
                "total_tasks": total_tasks,
                "last_case": {k: result[k] for k in (
                    "target_id", "case_id", "repeat_index", "status", "eval_passed", "e2e_ms"
                )},
            })

        async def _warmup(target: TargetSpec) -> None:
            for i in range(spec.defaults.warmup):
                await self._run_single_case(
                    run_id=run_id, spec=spec, target=target, case=spec.cases[i % len(spec.cases)],
                    api_key_overrides=api_key_overrides, warmup=True,
                )

        jobs = []
        try:
            if spec.defaults.warmup:
                jobs = [asyncio.create_task(_warmup(t)) for t in targets]
                await asyncio.gather(*jobs)
            jobs = [asyncio.create_task(_worker(t, c, i))
                    for i in range(repeat) for c in spec.cases for t in targets]
            await asyncio.gather(*jobs)

            # Aggregate summary per target
            summary: dict[str, Any] = {}
            for t in targets:
                t_results = [r for r in collected_results if r["target_id"] == t.id]
                start, end = windows[t.id]
                wall_ms = (end - start) * 1000.0
                agg = aggregate_target_metrics(t_results, wall_clock_ms=wall_ms)
                agg["target_id"] = t.id
                agg["role"] = t.role
                agg["model"] = t.model
                agg["provider"] = t.provider
                summary[t.id] = agg

            targets_meta = [{"id": t.id, "role": t.role, "model": t.model} for t in targets]
            diff_payload = compute_canary_diff(
                collected_results,
                targets_meta,
                judge_drop_threshold=spec.defaults.judge_drop_threshold,
            )

            spans = await asyncio.to_thread(db.list_run_spans, run_id)
            analytics = {
                "tool_leaderboard": compute_tool_leaderboard(spans),
                "tag_breakdown": compute_tag_breakdown(collected_results, targets_meta, diff_payload),
            }
            finished_iso = db.utc_now_iso()
            db.update_run_status(
                run_id,
                "completed",
                finished_at=finished_iso,
                completed_tasks=len(collected_results),
                summary=summary,
                diff=diff_payload,
                analytics=analytics,
            )
            self._broadcast(
                run_id,
                {
                    "type": "completed",
                    "run_id": run_id,
                    "finished_at": finished_iso,
                    "summary": summary,
                },
            )
        except Exception as exc:
            tb = traceback.format_exc()
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
            db.update_run_status(
                run_id,
                "failed",
                finished_at=db.utc_now_iso(),
                error_message=f"{exc}\n{tb}",
            )
            self._broadcast(run_id, {"type": "failed", "run_id": run_id, "error": str(exc)})

    async def _run_single_case(
        self,
        *,
        run_id: str,
        spec: SuiteSpec,
        target: TargetSpec,
        case: CaseSpec,
        api_key_overrides: dict[str, str],
        repeat_index: int = 0,
        warmup: bool = False,
        semaphore: asyncio.Semaphore | None = None,
        window: list[float] | None = None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        trace_id = str(uuid.uuid4())
        root_span_id = str(uuid.uuid4())
        root_start = 0.0

        messages = _build_initial_messages(target, case)
        openai_tools = _to_openai_tools(case.mock_tools)
        tool_map = {t.name: t for t in case.mock_tools}
        api_key = _resolve_target_api_key(target, api_key_overrides)
        base_url = resolve_env_placeholders(target.base_url)
        provider = get_provider(target.provider)

        total_in = 0
        total_out = 0
        first_ttft: float | None = None
        total_gen_ms = 0.0
        has_gen_ms = False
        token_source = "provider"
        final_output = ""
        tool_trace_notes: list[str] = []
        tool_calls_made: list[dict[str, Any]] = []
        status = "ok"
        error_msg: str | None = None
        error_tb: str | None = None

        if semaphore is not None:
            await semaphore.acquire()
        recorder = SpanRecorder(trace_id=trace_id, run_id=run_id)
        if window is not None and not window:
            window.extend([recorder.t0, recorder.t0])
        try:
            for turn in range(spec.defaults.max_tool_turns):
                llm_start = recorder.now_ms()
                try:
                    llm_res = await provider.chat(
                        model=target.model,
                        messages=messages,
                        base_url=base_url,
                        api_key=api_key,
                        params=target.params,
                        stream=spec.defaults.stream,
                        timeout_ms=spec.defaults.timeout_ms,
                        tools=openai_tools,
                        context_meta={
                            "case_id": case.id,
                            "target_id": target.id,
                            "mock_profile": target.mock_profile,
                            "turn": turn,
                            "repeat_index": repeat_index,
                        },
                    )
                except asyncio.TimeoutError as exc:
                    llm_end = recorder.now_ms()
                    status = "timeout"
                    error_msg = f"LLM 请求超时 ({spec.defaults.timeout_ms}ms): {exc}"
                    error_tb = traceback.format_exc()
                    recorder.add_span(
                        parent_span_id=root_span_id,
                        name=f"llm.chat #{turn + 1}",
                        kind="llm",
                        status="error",
                        start_ms=llm_start,
                        end_ms=llm_end,
                        model=target.model,
                        input_data={"messages": copy.deepcopy(messages), "params": redact_snapshot(target.params, (api_key,))},
                        error_message=error_msg,
                        error_traceback=error_tb,
                    )
                    break
                except Exception as exc:
                    llm_end = recorder.now_ms()
                    status = "timeout" if "timeout" in str(exc).lower() else "error"
                    error_msg = str(exc)
                    error_tb = traceback.format_exc()
                    recorder.add_span(
                        parent_span_id=root_span_id,
                        name=f"llm.chat #{turn + 1}",
                        kind="llm",
                        status="error",
                        start_ms=llm_start,
                        end_ms=llm_end,
                        model=target.model,
                        input_data={"messages": copy.deepcopy(messages), "params": redact_snapshot(target.params, (api_key,))},
                        error_message=error_msg,
                        error_traceback=error_tb,
                    )
                    break

                llm_end = recorder.now_ms()
                total_in += llm_res.input_tokens
                total_out += llm_res.output_tokens
                if llm_res.token_source == "estimated":
                    token_source = "estimated"
                if first_ttft is None and llm_res.ttft_ms is not None:
                    first_ttft = llm_res.ttft_ms
                if llm_res.generation_ms is not None:
                    total_gen_ms += llm_res.generation_ms
                    has_gen_ms = True

                llm_span = recorder.add_span(
                    parent_span_id=root_span_id,
                    name=f"llm.chat #{turn + 1}",
                    kind="llm",
                    status="ok",
                    start_ms=llm_start,
                    end_ms=llm_end,
                    input_tokens=llm_res.input_tokens,
                    output_tokens=llm_res.output_tokens,
                    ttft_ms=llm_res.ttft_ms,
                    model=target.model,
                    input_data={"messages": copy.deepcopy(messages), "tools": [t["function"]["name"] for t in openai_tools or []]},
                    output_data={
                        "content": llm_res.content,
                        "tool_calls": [
                            {"id": tc.id, "name": tc.name, "arguments": tc.arguments}
                            for tc in llm_res.tool_calls
                        ],
                        "finish_reason": llm_res.finish_reason,
                    },
                    metadata={"token_source": llm_res.token_source},
                )

                if not llm_res.tool_calls:
                    final_output = llm_res.content
                    break

                # Append assistant tool call request message
                messages.append(
                    {
                        "role": "assistant",
                        "content": llm_res.content or "",
                        "tool_calls": [
                            {
                                "id": tc.id,
                                "type": "function",
                                "function": {"name": tc.name, "arguments": tc.arguments},
                            }
                            for tc in llm_res.tool_calls
                        ],
                    }
                )

                # Execute mock tools & record child tool spans under the llm span
                for tc in llm_res.tool_calls:
                    t_start = recorder.now_ms()
                    mock_tool = tool_map.get(tc.name)
                    parsed_args: Any = tc.arguments
                    try:
                        parsed_args = json.loads(tc.arguments)
                    except Exception:
                        pass

                    if mock_tool:
                        if mock_tool.mock_latency_ms > 0:
                            await asyncio.sleep(mock_tool.mock_latency_ms / 1000.0)
                        t_end = recorder.now_ms()
                        if mock_tool.mock_error:
                            tb_str = (
                                f"Traceback (most recent call last):\n"
                                f'  File "agent/tools/{tc.name}.py", line 42, in execute\n'
                                f"    return upstream.fetch(args)\n"
                                f"ToolExecutionError: {mock_tool.mock_error}"
                            )
                            tool_payload = {"error": mock_tool.mock_error}
                            recorder.add_span(
                                parent_span_id=llm_span["id"],
                                name=f"tool:{tc.name}",
                                kind="tool",
                                status="error",
                                start_ms=t_start,
                                end_ms=t_end,
                                input_data=parsed_args,
                                output_data=tool_payload,
                                error_message=mock_tool.mock_error,
                                error_traceback=tb_str,
                            )
                            tool_trace_notes.append(f"{tc.name}({tc.arguments}) -> ERROR: {mock_tool.mock_error}")
                        else:
                            tool_payload = mock_tool.mock_response
                            recorder.add_span(
                                parent_span_id=llm_span["id"],
                                name=f"tool:{tc.name}",
                                kind="tool",
                                status="ok",
                                start_ms=t_start,
                                end_ms=t_end,
                                input_data=parsed_args,
                                output_data=tool_payload,
                            )
                            tool_trace_notes.append(f"{tc.name}({tc.arguments}) -> {json.dumps(tool_payload, ensure_ascii=False)}")
                    else:
                        t_end = recorder.now_ms()
                        tool_payload = {"error": f"Tool '{tc.name}' not registered in mock_tools"}
                        recorder.add_span(
                            parent_span_id=llm_span["id"],
                            name=f"tool:{tc.name}",
                            kind="tool",
                            status="error",
                            start_ms=t_start,
                            end_ms=t_end,
                            input_data=parsed_args,
                            output_data=tool_payload,
                            error_message=tool_payload["error"],
                        )
                        tool_trace_notes.append(f"{tc.name} -> ERROR: unregistered tool")

                    tool_span = recorder.spans[-1]
                    tool_calls_made.append({
                        "name": tc.name, "arguments": tc.arguments, "parsed_arguments": parsed_args,
                        "status": tool_span["status"], "duration_ms": tool_span["duration_ms"],
                    })
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": json.dumps(tool_payload, ensure_ascii=False),
                        }
                    )
            else:
                # Reached max tool turns without final text answer
                status = "error"
                error_msg = f"Reached max_tool_turns ({spec.defaults.max_tool_turns}) without final response"

        except Exception as exc:
            status = "error"
            error_msg = str(exc)
            error_tb = traceback.format_exc()

        finally:
            infer_end = time.perf_counter()
            if window is not None:
                window[1] = infer_end
            if semaphore is not None:
                semaphore.release()

        e2e_ms = round((infer_end - recorder.t0) * 1000, 2)
        # Run evaluators if request succeeded
        eval_dicts: list[dict[str, Any]] = []
        eval_passed = False
        eval_score: float | None = None

        if status == "ok" and not warmup:
            case_input_str = case.input or json.dumps(case.messages, ensure_ascii=False)
            tool_summary = "\n".join(tool_trace_notes)
            scores: list[float] = []
            required_ok = True

            for ev_spec in case.evaluators:
                ev_start = recorder.now_ms()
                try:
                    verdict = await run_evaluator(
                        ev_spec,
                        output_text=final_output,
                        case_input=case_input_str,
                        tool_trace_summary=tool_summary,
                        tool_calls_made=tool_calls_made,
                        judge_spec=spec.defaults.judge,
                        api_key_overrides=api_key_overrides,
                    )
                    ev_end = recorder.now_ms()
                    recorder.add_span(
                        parent_span_id=root_span_id,
                        name=f"eval:{ev_spec.type}",
                        kind="evaluator",
                        status="ok" if verdict.passed else "error",
                        start_ms=ev_start,
                        end_ms=ev_end,
                        input_tokens=verdict.input_tokens,
                        output_tokens=verdict.output_tokens,
                        model=verdict.model,
                        input_data=verdict.judge_input or {"type": ev_spec.type},
                        output_data=verdict.judge_output or {"passed": verdict.passed, "score": verdict.score, "reason": verdict.reason},
                        error_message=None if verdict.passed else verdict.reason,
                    )
                    eval_dicts.append(
                        {
                            "type": verdict.type,
                            "passed": verdict.passed,
                            "status": verdict.status,
                            "indeterminate": verdict.indeterminate,
                            "score": verdict.score,
                            "reason": verdict.reason,
                            "required": verdict.required,
                            "details": verdict.details,
                        }
                    )
                    if verdict.score is not None:
                        scores.append(verdict.score)
                    if verdict.required and not verdict.passed:
                        required_ok = False
                except Exception as exc:
                    ev_end = recorder.now_ms()
                    ev_tb = traceback.format_exc()
                    recorder.add_span(
                        parent_span_id=root_span_id,
                        name=f"eval:{ev_spec.type}",
                        kind="evaluator",
                        status="error",
                        start_ms=ev_start,
                        end_ms=ev_end,
                        error_message=str(exc),
                        error_traceback=ev_tb,
                    )
                    eval_dicts.append(
                        {
                            "type": ev_spec.type,
                            "passed": False,
                            "status": "error",
                            "indeterminate": ev_spec.type == "llm_judge",
                            "score": None if ev_spec.type == "llm_judge" else 0.0,
                            "reason": f"校验器执行异常: {exc}",
                            "required": ev_spec.required,
                            "details": {},
                        }
                    )
                    if ev_spec.type != "llm_judge":
                        scores.append(0.0)
                    if ev_spec.required:
                        required_ok = False

            eval_passed = required_ok
            eval_score = round(sum(scores) / len(scores), 4) if scores else (None if eval_dicts else 1.0)

        root_end = recorder.now_ms()
        tps = compute_tps(total_out, total_gen_ms if has_gen_ms else None, e2e_ms) if status == "ok" else None
        cost_usd = compute_cost_usd(total_in, total_out, target.pricing, target.model)

        # Prepend root span at index 0 so waterfall always starts with root
        root_span = {
            "id": root_span_id,
            "trace_id": trace_id,
            "run_id": run_id,
            "parent_span_id": None,
            "name": f"{target.id} / {case.id}",
            "kind": "root",
            "status": "ok" if status == "ok" else "error",
            "start_ms": root_start,
            "end_ms": root_end,
            "duration_ms": round(root_end - root_start, 2),
            "input_tokens": total_in,
            "output_tokens": total_out,
            "ttft_ms": round(first_ttft, 2) if first_ttft is not None else None,
            "model": target.model,
            "input": {"case_id": case.id, "input": case.input, "system": case.system, "tags": case.tags},
            "output": {"output_text": final_output, "eval_passed": eval_passed, "eval_score": eval_score},
            "error_message": error_msg,
            "error_traceback": error_tb,
            "metadata": {"target_id": target.id, "role": target.role, "cost_usd": cost_usd},
        }
        all_spans = [root_span, *recorder.spans]

        result = {
            "id": str(uuid.uuid4()),
            "run_id": run_id,
            "target_id": target.id,
            "target_role": target.role,
            "model": target.model,
            "case_id": case.id,
            "trace_id": trace_id,
            "status": status,
            "output_text": final_output,
            "error_message": error_msg,
            "error_traceback": error_tb,
            "ttft_ms": round(first_ttft, 2) if first_ttft is not None else None,
            "e2e_ms": e2e_ms,
            "repeat_index": repeat_index,
            "tags": case.tags,
            "tool_calls": tool_calls_made,
            "llm_ms": round(sum(sp["duration_ms"] for sp in recorder.spans if sp["kind"] == "llm"), 2),
            "tool_ms": round(sum(tc["duration_ms"] for tc in tool_calls_made), 2),
            "eval_ms": round(sum(sp["duration_ms"] for sp in recorder.spans if sp["kind"] == "evaluator"), 2),
            "tps": tps,
            "input_tokens": total_in,
            "output_tokens": total_out,
            "token_source": token_source,
            "cost_usd": cost_usd,
            "eval_passed": eval_passed,
            "eval_score": eval_score,
            "evaluators": eval_dicts,
        }
        return result, all_spans


run_manager = RunManager()
