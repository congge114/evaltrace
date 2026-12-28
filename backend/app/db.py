"""
SQLite persistence layer for Evals & Observability Dashboard.
Uses WAL mode and normalized tables: suites, runs, run_results, spans.
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Literal

DEFAULT_DB_PATH = Path(__file__).resolve().parents[2] / "data" / "evals.db"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_db_path() -> Path:
    env_path = os.environ.get("EVALS_DB_PATH")
    path = Path(env_path) if env_path else DEFAULT_DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(str(get_db_path()), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    return conn


@contextmanager
def get_conn() -> Iterator[sqlite3.Connection]:
    conn = _connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS suites (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    format TEXT NOT NULL DEFAULT 'yaml',
    raw_content TEXT NOT NULL,
    parsed_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    suite_id TEXT NOT NULL REFERENCES suites(id) ON DELETE CASCADE,
    suite_name TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    concurrency INTEGER NOT NULL,
    total_tasks INTEGER NOT NULL,
    completed_tasks INTEGER NOT NULL DEFAULT 0,
    targets_json TEXT NOT NULL,
    summary_json TEXT,
    diff_json TEXT,
    error_message TEXT,
    started_at TEXT,
    finished_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS run_results (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    target_id TEXT NOT NULL,
    target_role TEXT NOT NULL,
    model TEXT NOT NULL,
    case_id TEXT NOT NULL,
    trace_id TEXT NOT NULL,
    status TEXT NOT NULL,
    output_text TEXT,
    error_message TEXT,
    error_traceback TEXT,
    ttft_ms REAL,
    e2e_ms REAL NOT NULL,
    tps REAL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    token_source TEXT NOT NULL DEFAULT 'provider',
    cost_usd REAL NOT NULL DEFAULT 0.0,
    eval_passed INTEGER NOT NULL DEFAULT 0,
    eval_score REAL,
    evaluators_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_run_results_run_id ON run_results(run_id);
CREATE INDEX IF NOT EXISTS idx_run_results_trace_id ON run_results(trace_id);

CREATE TABLE IF NOT EXISTS spans (
    id TEXT PRIMARY KEY,
    trace_id TEXT NOT NULL,
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    parent_span_id TEXT,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    start_ms REAL NOT NULL,
    end_ms REAL NOT NULL,
    duration_ms REAL NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    ttft_ms REAL,
    model TEXT,
    input_json TEXT,
    output_json TEXT,
    error_message TEXT,
    error_traceback TEXT,
    metadata_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_spans_trace_id ON spans(trace_id);
CREATE INDEX IF NOT EXISTS idx_spans_run_id ON spans(run_id);

CREATE TABLE IF NOT EXISTS live_traces (
    trace_id TEXT PRIMARY KEY,
    service_name TEXT NOT NULL DEFAULT 'default',
    name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ok',
    model TEXT NOT NULL DEFAULT '',
    system_prompt TEXT,
    input_text TEXT,
    output_text TEXT,
    error_message TEXT,
    ttft_ms REAL,
    e2e_ms REAL NOT NULL DEFAULT 0.0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    tags_json TEXT NOT NULL DEFAULT '[]',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS live_spans (
    id TEXT PRIMARY KEY,
    trace_id TEXT NOT NULL REFERENCES live_traces(trace_id) ON DELETE CASCADE,
    run_id TEXT,
    parent_span_id TEXT,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    start_ms REAL NOT NULL,
    end_ms REAL NOT NULL,
    duration_ms REAL NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    ttft_ms REAL,
    model TEXT,
    input_json TEXT,
    output_json TEXT,
    error_message TEXT,
    error_traceback TEXT,
    metadata_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_live_traces_created_at ON live_traces(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_live_spans_trace_id ON live_spans(trace_id);
"""


def init_db() -> None:
    with get_conn() as conn:
        conn.executescript(SCHEMA_SQL)
        conn.execute("BEGIN IMMEDIATE")
        _ensure_columns(conn)


def _ensure_columns(conn: sqlite3.Connection) -> None:
    additions = {
        "runs": {
            "repeat_count": "INTEGER NOT NULL DEFAULT 1",
            "parent_run_id": "TEXT",
            "analytics_json": "TEXT",
        },
        "run_results": {
            "repeat_index": "INTEGER NOT NULL DEFAULT 0",
            "llm_ms": "REAL NOT NULL DEFAULT 0.0",
            "tool_ms": "REAL NOT NULL DEFAULT 0.0",
            "eval_ms": "REAL NOT NULL DEFAULT 0.0",
            "tags_json": "TEXT NOT NULL DEFAULT '[]'",
            "tool_calls_json": "TEXT NOT NULL DEFAULT '[]'",
        },
    }
    for table, columns in additions.items():
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        for name, definition in columns.items():
            if name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")


def _loads(value: str | None, default: Any = None) -> Any:
    if not value:
        return default
    return json.loads(value)


def _row_to_suite(row: sqlite3.Row) -> dict[str, Any]:
    parsed = _loads(row["parsed_json"], {})
    return {
        "id": row["id"],
        "name": row["name"],
        "description": row["description"],
        "format": row["format"],
        "raw_content": row["raw_content"],
        "parsed": parsed,
        "target_count": len(parsed.get("targets", [])),
        "case_count": len(parsed.get("cases", [])),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _row_to_run(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "suite_id": row["suite_id"],
        "suite_name": row["suite_name"],
        "label": row["label"],
        "status": row["status"],
        "concurrency": row["concurrency"],
        "repeat_count": row["repeat_count"],
        "parent_run_id": row["parent_run_id"],
        "analytics": _loads(row["analytics_json"]),
        "total_tasks": row["total_tasks"],
        "completed_tasks": row["completed_tasks"],
        "targets": _loads(row["targets_json"], []),
        "summary": _loads(row["summary_json"]),
        "diff": _loads(row["diff_json"]),
        "error_message": row["error_message"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "created_at": row["created_at"],
    }


def _row_to_result(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "run_id": row["run_id"],
        "target_id": row["target_id"],
        "target_role": row["target_role"],
        "model": row["model"],
        "case_id": row["case_id"],
        "repeat_index": row["repeat_index"],
        "llm_ms": row["llm_ms"],
        "tool_ms": row["tool_ms"],
        "eval_ms": row["eval_ms"],
        "tags": _loads(row["tags_json"], []),
        "tool_calls": _loads(row["tool_calls_json"], []),
        "trace_id": row["trace_id"],
        "status": row["status"],
        "output_text": row["output_text"],
        "error_message": row["error_message"],
        "error_traceback": row["error_traceback"],
        "ttft_ms": row["ttft_ms"],
        "e2e_ms": row["e2e_ms"],
        "tps": row["tps"],
        "input_tokens": row["input_tokens"],
        "output_tokens": row["output_tokens"],
        "token_source": row["token_source"],
        "cost_usd": row["cost_usd"],
        "eval_passed": bool(row["eval_passed"]),
        "eval_score": row["eval_score"],
        "evaluators": _loads(row["evaluators_json"], []),
        "created_at": row["created_at"],
    }


def _row_to_span(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "trace_id": row["trace_id"],
        "run_id": row["run_id"],
        "parent_span_id": row["parent_span_id"],
        "name": row["name"],
        "kind": row["kind"],
        "status": row["status"],
        "start_ms": row["start_ms"],
        "end_ms": row["end_ms"],
        "duration_ms": row["duration_ms"],
        "input_tokens": row["input_tokens"],
        "output_tokens": row["output_tokens"],
        "ttft_ms": row["ttft_ms"],
        "model": row["model"],
        "input": _loads(row["input_json"]),
        "output": _loads(row["output_json"]),
        "error_message": row["error_message"],
        "error_traceback": row["error_traceback"],
        "metadata": _loads(row["metadata_json"], {}),
    }


# --- Suite CRUD ---

def list_suites() -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM suites ORDER BY updated_at DESC").fetchall()
        return [_row_to_suite(r) for r in rows]


def get_suite(suite_id: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM suites WHERE id = ?", (suite_id,)).fetchone()
        return _row_to_suite(row) if row else None


def save_suite(
    suite_id: str,
    name: str,
    description: str,
    fmt: str,
    raw_content: str,
    parsed: dict[str, Any],
) -> dict[str, Any]:
    now = utc_now_iso()
    parsed_json = json.dumps(parsed, ensure_ascii=False)
    with get_conn() as conn:
        existing = conn.execute("SELECT id FROM suites WHERE id = ?", (suite_id,)).fetchone()
        if existing:
            conn.execute(
                """
                UPDATE suites
                SET name = ?, description = ?, format = ?, raw_content = ?, parsed_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (name, description, fmt, raw_content, parsed_json, now, suite_id),
            )
        else:
            conn.execute(
                """
                INSERT INTO suites (id, name, description, format, raw_content, parsed_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (suite_id, name, description, fmt, raw_content, parsed_json, now, now),
            )
        row = conn.execute("SELECT * FROM suites WHERE id = ?", (suite_id,)).fetchone()
        return _row_to_suite(row)


def delete_suite(suite_id: str) -> bool:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM suites WHERE id = ?", (suite_id,))
        return cur.rowcount > 0


# --- Run CRUD ---

def create_run(
    run_id: str,
    suite_id: str,
    suite_name: str,
    label: str,
    concurrency: int,
    total_tasks: int,
    targets: list[dict[str, Any]],
    repeat_count: int = 1,
    parent_run_id: str | None = None,
) -> dict[str, Any]:
    now = utc_now_iso()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO runs (
                id, suite_id, suite_name, label, status, concurrency,
                total_tasks, completed_tasks, targets_json, created_at, repeat_count, parent_run_id
            ) VALUES (?, ?, ?, ?, 'pending', ?, ?, 0, ?, ?, ?, ?)
            """,
            (run_id, suite_id, suite_name, label, concurrency, total_tasks, json.dumps(targets, ensure_ascii=False), now,
             repeat_count, parent_run_id),
        )
        row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        return _row_to_run(row)


def update_run_status(
    run_id: str,
    status: str,
    *,
    started_at: str | None = None,
    finished_at: str | None = None,
    completed_tasks: int | None = None,
    summary: dict[str, Any] | None = None,
    diff: dict[str, Any] | None = None,
    analytics: dict[str, Any] | None = None,
    error_message: str | None = None,
) -> None:
    fields: list[str] = ["status = ?"]
    values: list[Any] = [status]
    if started_at is not None:
        fields.append("started_at = ?")
        values.append(started_at)
    if finished_at is not None:
        fields.append("finished_at = ?")
        values.append(finished_at)
    if completed_tasks is not None:
        fields.append("completed_tasks = ?")
        values.append(completed_tasks)
    if summary is not None:
        fields.append("summary_json = ?")
        values.append(json.dumps(summary, ensure_ascii=False))
    if diff is not None:
        fields.append("diff_json = ?")
        values.append(json.dumps(diff, ensure_ascii=False))
    if analytics is not None:
        fields.append("analytics_json = ?")
        values.append(json.dumps(analytics, ensure_ascii=False))
    if error_message is not None:
        fields.append("error_message = ?")
        values.append(error_message)
    values.append(run_id)
    with get_conn() as conn:
        conn.execute(f"UPDATE runs SET {', '.join(fields)} WHERE id = ?", values)


def _increment_completed(conn: sqlite3.Connection, run_id: str) -> int:
    conn.execute("UPDATE runs SET completed_tasks = completed_tasks + 1 WHERE id = ?", (run_id,))
    row = conn.execute("SELECT completed_tasks FROM runs WHERE id = ?", (run_id,)).fetchone()
    return int(row["completed_tasks"]) if row else 0


def increment_run_completed(run_id: str) -> int:
    with get_conn() as conn:
        return _increment_completed(conn, run_id)


def list_runs(suite_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    with get_conn() as conn:
        if suite_id:
            rows = conn.execute(
                "SELECT * FROM runs WHERE suite_id = ? ORDER BY created_at DESC LIMIT ?",
                (suite_id, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM runs ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [_row_to_run(r) for r in rows]


def get_run(run_id: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        return _row_to_run(row) if row else None


def delete_run(run_id: str) -> bool:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM runs WHERE id = ?", (run_id,))
        return cur.rowcount > 0


# --- Results & Spans ---

def save_run_result_and_spans(result: dict[str, Any], spans: list[dict[str, Any]]) -> None:
    with get_conn() as conn:
        _insert_result_and_spans(conn, result, spans)


def save_run_result_spans_and_increment(result: dict[str, Any], spans: list[dict[str, Any]]) -> int:
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        run = conn.execute("SELECT status, completed_tasks FROM runs WHERE id = ?", (result["run_id"],)).fetchone()
        if run and run["status"] == "cancelled":
            return int(run["completed_tasks"])
        _insert_result_and_spans(conn, result, spans)
        return _increment_completed(conn, result["run_id"])


def _insert_result_and_spans(
    conn: sqlite3.Connection, result: dict[str, Any], spans: list[dict[str, Any]]
) -> None:
    now = utc_now_iso()
    conn.execute(
        """
        INSERT INTO run_results (
            id, run_id, target_id, target_role, model, case_id, trace_id,
            status, output_text, error_message, error_traceback,
            ttft_ms, e2e_ms, tps, input_tokens, output_tokens, token_source,
            cost_usd, eval_passed, eval_score, evaluators_json, created_at,
            repeat_index, llm_ms, tool_ms, eval_ms, tags_json, tool_calls_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            result["id"],
            result["run_id"],
            result["target_id"],
            result["target_role"],
            result["model"],
            result["case_id"],
            result["trace_id"],
            result["status"],
            result.get("output_text"),
            result.get("error_message"),
            result.get("error_traceback"),
            result.get("ttft_ms"),
            result["e2e_ms"],
            result.get("tps"),
            result.get("input_tokens", 0),
            result.get("output_tokens", 0),
            result.get("token_source", "provider"),
            result.get("cost_usd", 0.0),
            1 if result.get("eval_passed") else 0,
            result.get("eval_score"),
            json.dumps(result.get("evaluators", []), ensure_ascii=False),
            now,
            result.get("repeat_index", 0),
            result.get("llm_ms", 0.0),
            result.get("tool_ms", 0.0),
            result.get("eval_ms", 0.0),
            json.dumps(result.get("tags", []), ensure_ascii=False),
            json.dumps(result.get("tool_calls", []), ensure_ascii=False),
        ),
    )
    _insert_spans(conn, "spans", spans)


def _insert_spans(
    conn: sqlite3.Connection, table: Literal["spans", "live_spans"], spans: list[dict[str, Any]]
) -> None:
    for sp in spans:
        conn.execute(
            f"""
            INSERT INTO {table} (
                id, trace_id, run_id, parent_span_id, name, kind, status,
                start_ms, end_ms, duration_ms, input_tokens, output_tokens,
                ttft_ms, model, input_json, output_json, error_message,
                error_traceback, metadata_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sp["id"],
                sp["trace_id"],
                sp["run_id"],
                sp.get("parent_span_id"),
                sp["name"],
                sp["kind"],
                sp["status"],
                sp["start_ms"],
                sp["end_ms"],
                sp["duration_ms"],
                sp.get("input_tokens", 0),
                sp.get("output_tokens", 0),
                sp.get("ttft_ms"),
                sp.get("model"),
                json.dumps(sp.get("input"), ensure_ascii=False) if sp.get("input") is not None else None,
                json.dumps(sp.get("output"), ensure_ascii=False) if sp.get("output") is not None else None,
                sp.get("error_message"),
                sp.get("error_traceback"),
                json.dumps(sp.get("metadata", {}), ensure_ascii=False),
            ),
        )


def list_run_spans(run_id: str) -> list[dict[str, Any]]:
    with get_conn() as conn:
        return [_row_to_span(row) for row in conn.execute(
            "SELECT * FROM spans WHERE run_id = ? ORDER BY trace_id, start_ms", (run_id,)
        )]


def list_run_results(run_id: str) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM run_results WHERE run_id = ? ORDER BY case_id, target_id, repeat_index",
            (run_id,),
        ).fetchall()
        return [_row_to_result(r) for r in rows]


def _row_to_live_trace(row: sqlite3.Row) -> dict[str, Any]:
    trace = dict(row)
    trace["tags"] = _loads(trace.pop("tags_json"), [])
    trace["metadata"] = _loads(trace.pop("metadata_json"), {})
    return trace


def save_live_trace(trace: dict[str, Any], spans: list[dict[str, Any]]) -> dict[str, Any]:
    trace_id = trace["trace_id"]
    with get_conn() as conn:
        # REPLACE cascades to the previous span tree within this transaction.
        conn.execute(
            """
            INSERT OR REPLACE INTO live_traces (
                trace_id, service_name, name, status, model, system_prompt, input_text,
                output_text, error_message, ttft_ms, e2e_ms, input_tokens, output_tokens,
                cost_usd, tags_json, metadata_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                trace_id, trace.get("service_name", "default"), trace["name"],
                trace.get("status", "ok"), trace.get("model", ""), trace.get("system_prompt"),
                trace.get("input_text"), trace.get("output_text"), trace.get("error_message"),
                trace.get("ttft_ms"), trace.get("e2e_ms", 0), trace.get("input_tokens", 0),
                trace.get("output_tokens", 0), trace.get("cost_usd", 0),
                json.dumps(trace.get("tags", []), ensure_ascii=False),
                json.dumps(trace.get("metadata", {}), ensure_ascii=False),
                trace.get("created_at") or utc_now_iso(),
            ),
        )
        _insert_spans(conn, "live_spans", [
            {**span, "trace_id": trace_id, "run_id": None} for span in spans
        ])
        row = conn.execute("SELECT * FROM live_traces WHERE trace_id = ?", (trace_id,)).fetchone()
        return _row_to_live_trace(row)


def delete_live_trace(trace_id: str) -> bool:
    with get_conn() as conn:
        return conn.execute("DELETE FROM live_traces WHERE trace_id = ?", (trace_id,)).rowcount > 0


def list_traces(
    source: str = "all", service: str | None = None, status: str | None = None,
    model: str | None = None, q: str | None = None, min_e2e_ms: float | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    sql = """
        WITH traces AS (
            SELECT trace_id, 'live' AS source, service_name, name, NULL AS run_id,
                   NULL AS target_id, NULL AS case_id, model, status, NULL AS eval_passed,
                   ttft_ms, e2e_ms, input_tokens, output_tokens, cost_usd, tags_json,
                   input_text, output_text, error_message, created_at
            FROM live_traces WHERE :source IN ('all', 'live')
            UNION ALL
            SELECT r.trace_id, 'run', u.suite_name, r.target_id || ' / ' || r.case_id,
                   r.run_id, r.target_id, r.case_id, r.model, r.status, r.eval_passed,
                   r.ttft_ms, r.e2e_ms, r.input_tokens, r.output_tokens, r.cost_usd, r.tags_json,
                   (SELECT json_extract(s.input_json, '$.messages[#-1].content')
                    FROM spans s WHERE s.trace_id = r.trace_id AND s.kind = 'llm'
                    ORDER BY s.start_ms LIMIT 1),
                   r.output_text, r.error_message, r.created_at
            FROM run_results r JOIN runs u ON u.id = r.run_id
            WHERE :source IN ('all', 'run')
        )
        SELECT trace_id, source, service_name, name, run_id, target_id, case_id, model,
               status, eval_passed, ttft_ms, e2e_ms, input_tokens, output_tokens, cost_usd,
               tags_json, substr(input_text, 1, 200) AS input_preview,
               substr(output_text, 1, 200) AS output_preview, error_message, created_at
        FROM traces
        WHERE (:service IS NULL OR service_name = :service)
          AND (:status IS NULL OR status = :status)
          AND (:model IS NULL OR model = :model)
          AND (:minimum IS NULL OR e2e_ms >= :minimum)
          AND (:q IS NULL OR instr(lower(
              trace_id || ' ' || service_name || ' ' || name || ' ' || model || ' ' ||
              coalesce(input_text, '') || ' ' || coalesce(output_text, '') || ' ' ||
              coalesce(error_message, '') || ' ' || tags_json
          ), lower(:q)) > 0)
        ORDER BY created_at DESC LIMIT :limit
    """
    params = dict(source=source, service=service, status=status, model=model,
                  q=q, minimum=min_e2e_ms, limit=limit)
    with get_conn() as conn:
        rows = [dict(row) for row in conn.execute(sql, params)]
    for row in rows:
        row["tags"] = _loads(row.pop("tags_json"), [])
        if row["eval_passed"] is not None:
            row["eval_passed"] = bool(row["eval_passed"])
    return rows


def get_trace_detail(trace_id: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        conn.execute("BEGIN")
        res_row = conn.execute("SELECT * FROM run_results WHERE trace_id = ?", (trace_id,)).fetchone()
        span_rows = conn.execute(
            "SELECT * FROM spans WHERE trace_id = ? ORDER BY start_ms, duration_ms DESC",
            (trace_id,),
        ).fetchall()
        live = None
        result = _row_to_result(res_row) if res_row else None
        if not res_row and not span_rows:
            row = conn.execute("SELECT * FROM live_traces WHERE trace_id = ?", (trace_id,)).fetchone()
            if not row:
                return None
            live = _row_to_live_trace(row)
            result = {key: live[key] for key in (
                "trace_id", "model", "status", "e2e_ms", "ttft_ms", "input_tokens",
                "output_tokens", "cost_usd", "output_text", "error_message", "created_at", "tags",
            )}
            result.update(target_id=live["service_name"], case_id=live["name"], run_id=None)
            span_rows = conn.execute(
                """SELECT * FROM live_spans WHERE trace_id = ?
                   ORDER BY start_ms, kind = 'root' DESC, duration_ms DESC""", (trace_id,),
            ).fetchall()
        spans = [_row_to_span(r) for r in span_rows]
        total = max((s["end_ms"] for s in spans), default=0.0)
        return {
            "trace_id": trace_id,
            "source": "live" if live else "run",
            "result": result,
            "live_trace": live,
            "total_duration_ms": round(max(total, (result or {}).get("e2e_ms", 0)), 2),
            "spans": spans,
        }
