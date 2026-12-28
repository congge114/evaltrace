"""Run an EvalTrace suite locally or as a CI regression gate."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import uuid
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from .app import db
from .app.providers import close_providers
from .app.runner.executor import RunManager
from .app.runner.metrics import export_run_report
from .app.schemas import parse_suite_document


@contextmanager
def _run_database(temporary: bool):
    if not temporary:
        yield
        return
    previous = os.environ.get("EVALS_DB_PATH")
    with TemporaryDirectory() as directory:
        os.environ["EVALS_DB_PATH"] = str(Path(directory) / "evals.db")
        try:
            yield
        finally:
            if previous is None:
                os.environ.pop("EVALS_DB_PATH", None)
            else:
                os.environ["EVALS_DB_PATH"] = previous


async def _run(args: argparse.Namespace) -> int:
    raw = args.suite_path.read_text(encoding="utf-8")
    spec, fmt = parse_suite_document(raw)
    targets = None
    if args.targets is not None:
        targets = [value.strip() for value in args.targets.split(",")]
        missing = set(targets) - {t.id for t in spec.targets}
        if missing:
            raise ValueError(f"Unknown targets {sorted(missing)}")
    db.init_db()
    suite_id = str(uuid.uuid4())
    db.save_suite(suite_id, spec.name, spec.description, fmt, raw, spec.model_dump(mode="json", by_alias=True))
    manager = RunManager()
    try:
        row = manager.start_run(
            suite_id=suite_id, spec=spec, label=args.label, concurrency_override=args.concurrency,
            repeat=args.repeat, target_ids=targets,
        )
        await manager.wait_for_run(row["id"])
    finally:
        await close_providers()

    run = db.get_run(row["id"])
    if run["status"] != "completed":
        raise RuntimeError(run["error_message"] or run["status"])
    if args.json_out:
        content, _, _ = export_run_report(run, db.list_run_results(run["id"]), "json")
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(content, encoding="utf-8")

    print(f"EvalTrace · {spec.name} · {run['id']} · {run['completed_tasks']} samples")
    violations = []
    for tid, metrics in run["summary"].items():
        rate, p95 = metrics["eval_pass_rate"], metrics["e2e_p95_ms"]
        print(f"{tid}  pass={rate:.2%}  pass@{run['repeat_count']}={metrics['pass_at_k']:.2%}  "
              f"p95={p95} ms  errors={metrics['error_count']}  judge_errors={metrics['judge_error_count']}")
        if args.min_pass_rate is not None and rate < args.min_pass_rate:
            violations.append(f"{tid} pass rate {rate} < --min-pass-rate {args.min_pass_rate}")
        if args.max_p95_ms is not None and (p95 is None or p95 > args.max_p95_ms):
            violations.append(f"{tid} p95 {p95} ms exceeds or cannot verify --max-p95-ms {args.max_p95_ms}")

    regressions = 0
    for comp in run["diff"]["comparisons"]:
        regressions += comp["counts"]["regressed"]
        for item in comp["items"]:
            if item["verdict"] == "regressed":
                print(f"REGRESSED {comp['baseline_id']} -> {comp['canary_id']} / {item['case_id']}")
    print(f"Regressions = {regressions}")
    if args.max_regressions is not None and regressions > args.max_regressions:
        violations.append(f"regressions {regressions} > --max-regressions {args.max_regressions}")
    for violation in violations:
        print(f"FAIL  {violation}")
    return 2 if violations else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m backend.cli")
    run = parser.add_subparsers(required=True).add_parser("run")
    run.add_argument("suite_path", type=Path)
    run.add_argument("--concurrency", type=int, choices=range(1, 65), metavar="N")
    run.add_argument("--repeat", type=int, choices=range(1, 21), metavar="K")
    run.add_argument("--label", default="")
    run.add_argument("--targets")
    run.add_argument("--max-regressions", type=int)
    run.add_argument("--min-pass-rate", type=float)
    run.add_argument("--max-p95-ms", type=float)
    run.add_argument("--json-out", type=Path)
    run.add_argument("--no-save-db", action="store_true")
    args = parser.parse_args(argv)
    try:
        with _run_database(args.no_save_db):
            return asyncio.run(_run(args))
    except Exception as exc:
        print(f"EvalTrace failed · {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
