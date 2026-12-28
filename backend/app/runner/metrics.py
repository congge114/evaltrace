"""
Core metric computation & Baseline-vs-Canary regression diff logic.
"""

from __future__ import annotations

import csv
import difflib
import io
import json
from collections import Counter, defaultdict
import math
from typing import Any, Literal

from ..schemas import PricingSpec

# Fallback pricing (USD per 1M tokens) when YAML target.pricing is omitted
BUILTIN_PRICING: dict[str, tuple[float, float]] = {
    "claude-3-5-sonnet": (3.0, 15.0),
    "claude-3-7-sonnet": (3.0, 15.0),
    "claude-sonnet-4": (3.0, 15.0),
    "claude-3-5-haiku": (0.8, 4.0),
    "gpt-4o": (2.50, 10.00),
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4.1": (2.00, 8.00),
    "gpt-4.1-mini": (0.40, 1.60),
    "gpt-4.1-nano": (0.10, 0.40),
    "deepseek-chat": (0.27, 1.10),
    "deepseek-reasoner": (0.55, 2.19),
    "qwen-max": (1.60, 6.40),
    "qwen-plus": (0.40, 1.20),
    "qwen2.5-14b-instruct-q8": (0.0, 0.0),
    "qwen2.5-14b-instruct-q4": (0.0, 0.0),
}


def percentile(values: list[float], p: float) -> float | None:
    """Linear-interpolated percentile over non-empty numeric values."""
    if not values:
        return None
    s = sorted(values)
    if len(s) == 1:
        return round(s[0], 2)
    k = (len(s) - 1) * (p / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return round(s[int(k)], 2)
    val = s[f] + (k - f) * (s[c] - s[f])
    return round(val, 2)


def compute_tps(output_tokens: int, generation_ms: float | None, e2e_ms: float) -> float | None:
    if output_tokens <= 0:
        return 0.0
    if generation_ms is not None and generation_ms > 0 and output_tokens > 1:
        return round(output_tokens / (generation_ms / 1000.0), 2)
    if e2e_ms > 0:
        return round(output_tokens / (e2e_ms / 1000.0), 2)
    return None


def compute_cost_usd(
    input_tokens: int,
    output_tokens: int,
    pricing: PricingSpec | None,
    model: str,
) -> float:
    if pricing is not None:
        p_in, p_out = pricing.input_per_1m, pricing.output_per_1m
    else:
        key = model.lower()
        p_in, p_out = BUILTIN_PRICING.get(key, (0.0, 0.0))
        if (p_in, p_out) == (0.0, 0.0):
            for known, rates in BUILTIN_PRICING.items():
                if known in key:
                    p_in, p_out = rates
                    break
    cost = (input_tokens * p_in + output_tokens * p_out) / 1_000_000.0
    return round(cost, 6)


def _extract_judge_score(result: dict[str, Any]) -> float | None:
    scores = [
        float(ev["score"])
        for ev in result.get("evaluators", [])
        if ev.get("type") == "llm_judge" and ev.get("score") is not None and not ev.get("indeterminate")
    ]
    if not scores:
        return None
    return round(sum(scores) / len(scores), 4)


def _passed(row: dict[str, Any]) -> bool:
    return row["status"] == "ok" and bool(row.get("eval_passed"))


def _judge_errors(row: dict[str, Any]) -> int:
    return sum(1 for ev in row.get("evaluators", [])
               if ev["type"] == "llm_judge" and (ev.get("indeterminate") or ev.get("status") == "error"))


def _mean(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 4) if values else None


def _case_groups(rows: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    groups = defaultdict(list)
    for index, row in enumerate(rows):
        groups[row.get("case_id", index)].append(row)
    return groups


def aggregate_target_metrics(
    results: list[dict[str, Any]],
    wall_clock_ms: float,
) -> dict[str, Any]:
    total = len(results)
    ok_results = [r for r in results if r["status"] == "ok"]
    error_count = total - len(ok_results)

    ttfts = [r["ttft_ms"] for r in ok_results if r.get("ttft_ms") is not None]
    e2es = [r["e2e_ms"] for r in ok_results if r.get("e2e_ms") is not None]
    tpss = [r["tps"] for r in ok_results if r.get("tps") is not None]

    total_in = sum(int(r.get("input_tokens") or 0) for r in results)
    total_out = sum(int(r.get("output_tokens") or 0) for r in results)
    total_cost = round(sum(float(r.get("cost_usd") or 0.0) for r in results), 6)

    passed_count = sum(map(_passed, results))
    rates = [sum(map(_passed, group)) / len(group) for group in _case_groups(results).values()]
    timings = {key: sum(r.get(key, 0.0) for r in ok_results) for key in ("llm_ms", "tool_ms", "eval_ms")}
    elapsed = sum(e2es)

    judge_scores = [s for r in ok_results if (s := _extract_judge_score(r)) is not None]

    tps_agg = (
        round(total_out / (wall_clock_ms / 1000.0), 2)
        if wall_clock_ms > 0 and total_out > 0
        else 0.0
    )

    return {
        "case_count": total,
        "ok_count": len(ok_results),
        "error_count": error_count,
        "request_success_rate": round(len(ok_results) / total, 4) if total else 0.0,
        "eval_pass_rate": round(passed_count / total, 4) if total else 0.0,
        "avg_judge_score": _mean(judge_scores),
        "judge_error_count": sum(map(_judge_errors, results)),
        "pass_at_1": _mean(rates) or 0.0,
        "pass_at_k": round(sum(rate > 0 for rate in rates) / len(rates), 4) if rates else 0.0,
        "flaky_case_count": sum(0 < rate < 1 for rate in rates),
        "ttft_p99_ms": percentile(ttfts, 99),
        "e2e_p99_ms": percentile(e2es, 99),
        **{f"avg_{k}": round(v / len(ok_results), 2) if ok_results else 0.0 for k, v in timings.items()},
        "llm_time_ratio": round(timings["llm_ms"] / elapsed, 4) if elapsed else 0.0,
        "tool_time_ratio": round(timings["tool_ms"] / elapsed, 4) if elapsed else 0.0,
        "ttft_p50_ms": percentile(ttfts, 50),
        "ttft_p95_ms": percentile(ttfts, 95),
        "e2e_p50_ms": percentile(e2es, 50),
        "e2e_p95_ms": percentile(e2es, 95),
        "tps_median": percentile(tpss, 50),
        "tps_aggregate": tps_agg,
        "total_input_tokens": total_in,
        "total_output_tokens": total_out,
        "total_cost_usd": total_cost,
        "wall_clock_ms": round(wall_clock_ms, 2),
    }


def compute_line_diff(a_text: str, b_text: str) -> list[dict[str, str]]:
    a_lines = (a_text or "").splitlines()
    b_lines = (b_text or "").splitlines()
    sm = difflib.SequenceMatcher(a=a_lines, b=b_lines)
    chunks: list[dict[str, str]] = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            for line in a_lines[i1:i2]:
                chunks.append({"type": "equal", "text": line})
        elif tag == "delete":
            for line in a_lines[i1:i2]:
                chunks.append({"type": "del", "text": line})
        elif tag == "insert":
            for line in b_lines[j1:j2]:
                chunks.append({"type": "add", "text": line})
        elif tag == "replace":
            for line in a_lines[i1:i2]:
                chunks.append({"type": "del", "text": line})
            for line in b_lines[j1:j2]:
                chunks.append({"type": "add", "text": line})
    return chunks


def _delta(a: float | None, b: float | None) -> float | None:
    if a is None or b is None:
        return None
    return round(b - a, 4)


def _case_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    # Prefer a failing trace for inspection while keeping rates over all repeats.
    sample = min(rows, key=lambda r: (r["status"] == "ok", _passed(r), r.get("repeat_index", 0)))
    passed = sum(map(_passed, rows))
    scores = [s for r in rows if (s := _extract_judge_score(r)) is not None]
    output = sample.get("output_text") or ""
    if sample["status"] != "ok" and not output:
        output = f"[ERROR] {sample.get('error_message')}"
    return {
        **{k: sample.get(k) for k in (
            "trace_id", "status", "eval_passed", "eval_score", "ttft_ms", "e2e_ms", "tps",
            "input_tokens", "output_tokens", "cost_usd", "evaluators", "repeat_index",
        )},
        "output_text": output,
        "judge_score": _mean(scores),
        "pass_count": passed,
        "repeat_count": len(rows),
        "pass_rate": round(passed / len(rows), 4),
        "flaky": 0 < passed < len(rows),
        "indeterminate": any(map(_judge_errors, rows)),
    }


def _independent_pass_rate(rows: list[dict[str, Any]]) -> float:
    # When the judge failed, only compare request and required non-judge outcomes.
    return sum(
        r["status"] == "ok" and all(
            ev.get("passed") for ev in r.get("evaluators", [])
            if ev["type"] != "llm_judge" and ev.get("required", True)
        ) for r in rows
    ) / len(rows)


def _compare_cases(base_rows: list[dict[str, Any]], head_rows: list[dict[str, Any]],
                   judge_drop_threshold: float) -> dict[str, Any]:
    base = _case_groups(base_rows)
    head = _case_groups(head_rows)
    priority = {"regressed": 0, "improved": 1, "changed": 2, "unchanged": 3}
    counts = dict.fromkeys(priority, 0)
    items = []
    for cid in base.keys() & head.keys():
        b, h = _case_summary(base[cid]), _case_summary(head[cid])
        uncertain = b["indeterminate"] or h["indeterminate"]
        rate_delta = h["pass_rate"] - b["pass_rate"]
        judge_delta = _delta(b["judge_score"], h["judge_score"])
        if uncertain:
            rate_delta = _independent_pass_rate(head[cid]) - _independent_pass_rate(base[cid])
            judge_delta = None
        if (rate_delta < 0 or (b["status"] == "ok" and h["status"] != "ok")
                or (judge_delta is not None and judge_delta <= -judge_drop_threshold)):
            verdict = "regressed"
        elif (rate_delta > 0 or (b["status"] != "ok" and h["status"] == "ok")
              or (judge_delta is not None and judge_delta >= judge_drop_threshold)):
            verdict = "improved"
        elif b["output_text"] != h["output_text"]:
            verdict = "changed"
        else:
            verdict = "unchanged"
        counts[verdict] += 1
        items.append({
            "case_id": cid, "verdict": verdict, "baseline": b, "canary": h,
            "indeterminate": uncertain,
            "deltas": {
                **{key: _delta(b[key], h[key]) for key in ("ttft_ms", "e2e_ms", "tps", "cost_usd", "pass_rate")},
                "judge_score": judge_delta,
            },
            "diff_lines": compute_line_diff(b["output_text"], h["output_text"]),
        })
    items.sort(key=lambda item: (priority[item["verdict"]], item["case_id"]))
    return {"counts": counts, "items": items}


def compute_canary_diff(
    results: list[dict[str, Any]],
    targets: list[dict[str, Any]],
    judge_drop_threshold: float = 0.15,
) -> dict[str, Any]:
    if not targets:
        return {"baseline_id": None, "comparisons": []}
    baseline = next((t for t in targets if t.get("role") == "baseline"), targets[0])
    by_target = defaultdict(list)
    for result in results:
        by_target[result["target_id"]].append(result)
    comparisons = []
    for target in targets:
        if target["id"] == baseline["id"]:
            continue
        comparisons.append({
            "baseline_id": baseline["id"], "baseline_model": baseline.get("model"),
            "canary_id": target["id"], "canary_model": target.get("model"),
            **_compare_cases(by_target[baseline["id"]], by_target[target["id"]], judge_drop_threshold),
        })
    return {"baseline_id": baseline["id"], "comparisons": comparisons}


def compute_tool_leaderboard(spans: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped = defaultdict(list)
    total = 0.0
    for span in spans:
        if span["kind"] == "tool":
            grouped[span["name"].removeprefix("tool:")].append(span)
            total += span["duration_ms"]
    rows = []
    for name, calls in grouped.items():
        durations = [sp["duration_ms"] for sp in calls]
        errors = sum(sp["status"] != "ok" for sp in calls)
        elapsed = sum(durations)
        rows.append({
            "tool_name": name, "call_count": len(calls), "error_count": errors,
            "error_rate": round(errors / len(calls), 4),
            "p50_ms": percentile(durations, 50), "p95_ms": percentile(durations, 95),
            "p99_ms": percentile(durations, 99), "total_ms": round(elapsed, 2),
            "time_share_pct": round(100 * elapsed / total, 2) if total else 0.0,
            "max_calls_per_trace": max(Counter(sp["trace_id"] for sp in calls).values()),
        })
    return sorted(rows, key=lambda row: (-row["total_ms"], row["tool_name"]))


def compute_tag_breakdown(results: list[dict[str, Any]], targets: list[dict[str, Any]],
                          diff_payload: dict[str, Any]) -> list[dict[str, Any]]:
    regressions = {
        (comp["canary_id"], item["case_id"])
        for comp in diff_payload.get("comparisons", []) for item in comp["items"]
        if item["verdict"] == "regressed"
    }
    groups = defaultdict(lambda: defaultdict(list))
    for row in results:
        for tag in set(row.get("tags", [])):
            groups[tag][row["target_id"]].append(row)
    breakdown = []
    for tag, by_target in sorted(groups.items()):
        stats = {}
        for target in targets:
            tid = target["id"]
            samples = by_target[tid]
            cases = _case_groups(samples)
            scores = [s for row in samples if (s := _extract_judge_score(row)) is not None]
            stats[tid] = {
                "case_count": len(cases),
                "pass_rate": round(sum(map(_passed, samples)) / len(samples), 4) if samples else 0.0,
                "avg_judge_score": _mean(scores),
                "regressed_count": sum((tid, cid) in regressions for cid in cases),
            }
        breakdown.append({"tag": tag, "targets": stats})
    return breakdown


def redact_snapshot(value: Any, secrets: tuple[str, ...] = ()) -> Any:
    if isinstance(value, dict):
        return {k: redact_snapshot(v, secrets) for k, v in value.items()
                if k.lower().replace("-", "_") not in {"api_key", "apikey", "x_api_key", "authorization"}}
    if isinstance(value, list):
        return [redact_snapshot(item, secrets) for item in value]
    if isinstance(value, str):
        for secret in secrets:
            if secret:
                value = value.replace(secret, "[REDACTED]")
    return value


def _prompt_snapshot(run: dict[str, Any], target_id: str) -> dict[str, Any]:
    target = next((t for t in run["targets"] if t["id"] == target_id), None)
    if target is None:
        raise ValueError(f"Unknown target {target_id} in run {run['id']}")
    return redact_snapshot({"system_prompt": target.get("system_prompt") or "",
                            "params": target.get("params") or {}}, (target.get("api_key"),))


def compute_cross_run_diff(
    base_run: dict[str, Any], base_results: list[dict[str, Any]], base_target_id: str,
    head_run: dict[str, Any], head_results: list[dict[str, Any]], head_target_id: str,
    judge_drop_threshold: float = 0.15,
) -> dict[str, Any]:
    base = _prompt_snapshot(base_run, base_target_id)
    head = _prompt_snapshot(head_run, head_target_id)
    before = [r for r in base_results if r["target_id"] == base_target_id]
    after = [r for r in head_results if r["target_id"] == head_target_id]
    def render(snapshot: dict[str, Any]) -> str:
        return snapshot["system_prompt"] + "\n" + json.dumps(snapshot["params"], ensure_ascii=False, sort_keys=True, indent=2)

    return {
        "base_run_id": base_run["id"], "head_run_id": head_run["id"],
        "base_target_id": base_target_id, "head_target_id": head_target_id,
        **_compare_cases(before, after, judge_drop_threshold),
        "prompt_diff": {"base": base, "head": head, "changed": base != head,
                        "diff_lines": compute_line_diff(render(base), render(head))},
    }


def export_run_report(run: dict[str, Any], results: list[dict[str, Any]],
                      fmt: Literal["markdown", "json", "csv"]) -> tuple[str, str, str]:
    name = f"evaltrace-{run['id']}"
    if fmt == "json":
        report = json.dumps({"run": run, "results": results}, ensure_ascii=False, indent=2)
        return report, "application/json", name + ".json"
    if fmt == "csv":
        buf = io.StringIO()
        keys = ["target_id", "case_id", "repeat_index", "model", "trace_id", "status", "eval_passed",
                "eval_score", "ttft_ms", "e2e_ms", "llm_ms", "tool_ms", "eval_ms", "tps", "input_tokens",
                "output_tokens", "cost_usd", "output_text", "error_message"]
        writer = csv.DictWriter(buf, keys, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(results)
        return buf.getvalue(), "text/csv", name + ".csv"
    if fmt != "markdown":
        raise ValueError(f"Unsupported format {fmt}")

    def cell(value: Any) -> str:
        return str(value).replace("|", "\\|").replace("\n", "<br>")

    lines = [f"# EvalTrace · {run.get('suite_name', '')}", "", f"Run {run['id']} · {run.get('status', '')}", "",
             "| Target | Pass rate | Pass@k | P95 (ms) | Cost (USD) |",
             "|---|---:|---:|---:|---:|"]
    for tid, m in (run.get("summary") or {}).items():
        lines.append(f"| {cell(tid)} | {m.get('eval_pass_rate')} | {m.get('pass_at_k')} | "
                     f"{m.get('e2e_p95_ms')} | {m.get('total_cost_usd')} |")
    lines.extend(["", "## Regressions", ""])
    for comp in (run.get("diff") or {}).get("comparisons", []):
        for item in comp["items"]:
            if item["verdict"] == "regressed":
                lines.append(f"- {comp['canary_id']} / {item['case_id']}")
    lines.extend(["", "## Results", "", "| Target | Case | Repeat | Status | Passed | E2E (ms) |",
                  "|---|---|---:|---|---|---:|"])
    for row in results:
        lines.append("| " + " | ".join(cell(row.get(k, "")) for k in
                     ("target_id", "case_id", "repeat_index", "status", "eval_passed", "e2e_ms")) + " |")
    return "\n".join(lines) + "\n", "text/markdown", name + ".md"
