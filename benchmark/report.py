"""Generate machine-readable (JSON/CSV) and Markdown benchmark comparison reports."""

from __future__ import annotations

import csv
from dataclasses import asdict
import json
from pathlib import Path
from typing import Any

from benchmark.models import ContextMode, utc_now_iso
from benchmark.scoring import (
    ProviderScorecard,
    build_provider_case_matrix,
    compute_provider_scorecard,
    compute_shared_case_intersection,
)
from benchmark.storage import BenchmarkStore


def _fmt_pct(val: float | None) -> str:
    return f"{val:.1%}" if val is not None else "N/A"


def _fmt_num(val: float | None) -> str:
    return f"{val:.3f}" if val is not None else "N/A"


def _fmt_bounds(low: float | None, high: float | None) -> str:
    if low is None or high is None:
        return "N/A"
    return f"[{low:.3f}, {high:.3f}]"


def _format_cell(cell: dict[str, Any]) -> str:
    status = cell["status"]
    rep = f" (+{cell['repeats']}r)" if cell.get("repeats") else ""
    if status == "completed":
        return f"OK TP:{cell['tp']} FP:{cell['fp']} FN:{cell['fn']}{rep}"
    short = {
        "failed": "ERR",
        "quota_stopped": "QUOTA",
        "timed_out": "TIMEOUT",
        "pending_manual_setup": "SETUP",
        "unattempted": "UNATTEMPTED",
    }.get(status, status.upper())
    return f"{short}{rep}"


def generate_reports(
    store: BenchmarkStore,
    output_dir: Path,
    providers: list[str],
    case_ids: list[str],
    context_mode: ContextMode = ContextMode.CODE_ONLY,
    run_id: str | None = None,
) -> dict[str, Path]:
    """Generate JSON, CSV, and Markdown benchmark outputs from persisted attempts & judgments."""
    output_dir.mkdir(parents=True, exist_ok=True)
    attempts = store.list_attempts(run_id=run_id)
    judgments = store.list_judgments()

    scorecards: list[ProviderScorecard] = [
        compute_provider_scorecard(p, context_mode, case_ids, attempts, judgments)
        for p in providers
    ]
    matrix = build_provider_case_matrix(providers, case_ids, context_mode, attempts, judgments)
    shared_cases = compute_shared_case_intersection(scorecards)
    shared_scorecards = (
        [
            compute_provider_scorecard(p, context_mode, shared_cases, attempts, judgments)
            for p in providers
            if any(s.provider == p and s.completed_primary > 0 for s in scorecards)
        ]
        if shared_cases
        else []
    )

    summary_json_path = output_dir / f"summary_{context_mode.value}.json"
    scorecards_csv_path = output_dir / f"scorecards_{context_mode.value}.csv"
    matrix_csv_path = output_dir / f"matrix_{context_mode.value}.csv"
    markdown_path = output_dir / f"report_{context_mode.value}.md"

    payload = {
        "generated_at": utc_now_iso(),
        "run_id": run_id or "all",
        "context_mode": context_mode.value,
        "providers": providers,
        "case_ids": case_ids,
        "shared_completed_cases": shared_cases,
        "scorecards": [asdict(s) for s in scorecards],
        "shared_case_scorecards": [asdict(s) for s in shared_scorecards],
        "matrix": matrix,
    }
    summary_json_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    with scorecards_csv_path.open("w", newline="", encoding="utf-8") as f:
        fieldnames = [
            "provider",
            "context_mode",
            "scheduled_cases",
            "completed_primary",
            "failed",
            "quota_stopped",
            "timed_out",
            "pending_manual_setup",
            "unattempted",
            "repeat_runs",
            "completion_rate",
            "tp",
            "fp",
            "fn",
            "uncertain",
            "duplicate",
            "missed_critical",
            "precision",
            "precision_lower_bound",
            "precision_upper_bound",
            "recall",
            "f1",
            "findings_per_completed_review",
        ]
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for sc in scorecards:
            row = asdict(sc)
            row.pop("completed_case_ids", None)
            writer.writerow(row)

    with matrix_csv_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["provider", *case_ids])
        for p in providers:
            writer.writerow([p, *[_format_cell(matrix[p][cid]) for cid in case_ids]])

    lines = [
        f"# AI Review Benchmark Summary ({context_mode.value})",
        "",
        f"- Generated: `{payload['generated_at']}`",
        f"- Run filter: `{payload['run_id']}`",
        f"- Scheduled cases per provider: `{len(case_ids)}` ({', '.join(case_ids)})",
        f"- Shared completed cases across active providers: `{', '.join(shared_cases) if shared_cases else 'None yet'}`",
        "",
        "## Provider Scorecards (Explicit Denominators)",
        "",
        "| Provider | Completed / Scheduled | Err | Quota | Timeout | Setup | Unattempted | Repeats | TP | FP | FN | Unc | MissCrit | Precision | PrecBounds | Recall | F1 | Findings/Rev |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for s in scorecards:
        lines.append(
            f"| {s.provider} | {s.completed_primary}/{s.scheduled_cases} ({_fmt_pct(s.completion_rate)}) "
            f"| {s.failed} | {s.quota_stopped} | {s.timed_out} | {s.pending_manual_setup} | {s.unattempted} | {s.repeat_runs} "
            f"| {s.tp} | {s.fp} | {s.fn} | {s.uncertain} | {s.missed_critical} "
            f"| {_fmt_num(s.precision)} | {_fmt_bounds(s.precision_lower_bound, s.precision_upper_bound)} | {_fmt_num(s.recall)} | {_fmt_num(s.f1)} "
            f"| {_fmt_num(s.findings_per_completed_review)} |"
        )

    lines.extend(
        [
            "",
            "## Provider-by-Case Matrix",
            "",
            "| Provider | " + " | ".join(case_ids) + " |",
            "| --- | " + " | ".join("---" for _ in case_ids) + " |",
        ]
    )
    for p in providers:
        cells = [_format_cell(matrix[p][cid]) for cid in case_ids]
        lines.append(f"| {p} | " + " | ".join(cells) + " |")

    if shared_scorecards:
        lines.extend(
            [
                "",
                f"## Shared-Case Slice ({', '.join(shared_cases)})",
                "",
                "| Provider | Completed | TP | FP | FN | Precision | Recall | F1 |",
                "| --- | --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for s in shared_scorecards:
            lines.append(
                f"| {s.provider} | {s.completed_primary}/{s.scheduled_cases} | {s.tp} | {s.fp} | {s.fn} "
                f"| {_fmt_num(s.precision)} | {_fmt_num(s.recall)} | {_fmt_num(s.f1)} |"
            )

    markdown_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {
        "summary_json": summary_json_path,
        "scorecards_csv": scorecards_csv_path,
        "matrix_csv": matrix_csv_path,
        "markdown": markdown_path,
    }
