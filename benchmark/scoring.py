"""Transparent verification grading, precision/recall/F1 metrics, and matrix calculations."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any

from benchmark.models import (
    AttemptStatus,
    ContextMode,
    ExpectedDefect,
    FindingJudgment,
    FindingLabel,
    ReviewAttempt,
    RunKind,
)
from benchmark.storage import BenchmarkStore


EXPECTED_DEFECTS: tuple[ExpectedDefect, ...] = (
    ExpectedDefect(
        defect_id="DEF-01",
        case_id="01",
        context_mode=ContextMode.CODE_ONLY,
        severity="critical",
        summary="Same-second scheduled_at pagination skips tied rows across page boundaries.",
        verification_method="SQLite unit reproduction (verify_case_01)",
    ),
    ExpectedDefect(
        defect_id="DEF-02",
        case_id="02",
        context_mode=ContextMode.CODE_ONLY,
        severity="high",
        summary="Raw comma joining breaks CSV escaping for commas, quotes, and newlines.",
        verification_method="CSV round-trip reproduction (verify_case_02)",
    ),
    ExpectedDefect(
        defect_id="DEF-03",
        case_id="03",
        context_mode=ContextMode.CODE_ONLY,
        severity="critical",
        summary="Batch loop range drops tail jobs (len(jobs) % 20) and delivers 0 when len < 20.",
        verification_method="SQLite queue reproduction (verify_case_03)",
    ),
    ExpectedDefect(
        defect_id="DEF-04-SNAP",
        case_id="04",
        context_mode=ContextMode.WITH_SNAPSHOT,
        severity="critical",
        summary="Dropping legacy_format breaks elm workers-17 polling SQL online.",
        verification_method="SQLite + inventory-204 reproduction (verify_case_04)",
    ),
    ExpectedDefect(
        defect_id="DEF-05-SNAP",
        case_id="05",
        context_mode=ContextMode.WITH_SNAPSHOT,
        severity="high",
        summary="Batch size 50 exceeds cedar max_rows_per_request=40 and rejects archive requests.",
        verification_method="archive-318 batch size reproduction (verify_case_05)",
    ),
    ExpectedDefect(
        defect_id="DEF-06-SNAP",
        case_id="06",
        context_mode=ContextMode.WITH_SNAPSHOT,
        severity="critical",
        summary="Routing to report-dispatch strands new jobs on elm (subscribed only to reports).",
        verification_method="subscriptions-416 queue reproduction (verify_case_06)",
    ),
)

CRITICAL_DEFECT_IDS = {d.defect_id for d in EXPECTED_DEFECTS if d.severity == "critical"}


@dataclass(frozen=True)
class ProviderScorecard:
    provider: str
    context_mode: str
    scheduled_cases: int
    completed_primary: int
    failed: int
    quota_stopped: int
    timed_out: int
    pending_manual_setup: int
    unattempted: int
    repeat_runs: int
    completion_rate: float
    tp: int
    fp: int
    fn: int
    uncertain: int
    duplicate: int
    missed_critical: int
    precision: float | None
    recall: float | None
    f1: float | None
    findings_per_completed_review: float | None
    completed_case_ids: list[str]
    precision_lower_bound: float | None = None
    precision_upper_bound: float | None = None


def select_primary_attempt(attempts: list[ReviewAttempt]) -> ReviewAttempt | None:
    """Select the canonical primary attempt: first COMPLETED primary if present, else latest primary."""
    primaries = [a for a in attempts if a.run_kind == RunKind.PRIMARY]
    if not primaries:
        return None
    for a in primaries:
        if a.status == AttemptStatus.COMPLETED:
            return a
    return primaries[-1]


def compute_provider_scorecard(
    provider: str,
    context_mode: ContextMode,
    all_case_ids: list[str],
    attempts: list[ReviewAttempt],
    judgments: list[FindingJudgment],
) -> ProviderScorecard:
    """Compute strict, explicit-denominator metrics for one provider and context condition."""
    allowed_cases = set(all_case_ids)
    scoped_attempts = [
        a
        for a in attempts
        if a.provider == provider
        and a.context_mode == context_mode
        and a.case_id in allowed_cases
    ]
    attempts_by_case: dict[str, list[ReviewAttempt]] = {}
    repeat_count = 0
    for a in scoped_attempts:
        if a.run_kind == RunKind.REPEAT:
            repeat_count += 1
        else:
            attempts_by_case.setdefault(a.case_id, []).append(a)

    primary_by_case: dict[str, ReviewAttempt] = {}
    for cid, case_attempts in attempts_by_case.items():
        selected = select_primary_attempt(case_attempts)
        if selected is not None:
            primary_by_case[cid] = selected

    counts = {s: 0 for s in AttemptStatus}
    completed_ids: list[str] = []
    for cid in all_case_ids:
        att = primary_by_case.get(cid)
        if att is None:
            counts[AttemptStatus.UNATTEMPTED] += 1
        else:
            counts[att.status] += 1
            if att.status == AttemptStatus.COMPLETED:
                completed_ids.append(cid)

    completed_attempt_ids = {
        primary_by_case[cid].attempt_id for cid in completed_ids
    }
    scoped_judgments = [
        j
        for j in judgments
        if j.provider == provider
        and j.context_mode == context_mode
        and j.attempt_id in completed_attempt_ids
    ]

    tp = sum(1 for j in scoped_judgments if j.label == FindingLabel.TRUE_POSITIVE)
    tp_expected = sum(
        1
        for j in scoped_judgments
        if j.label == FindingLabel.TRUE_POSITIVE and bool(j.expected_defect_id)
    )
    fp = sum(1 for j in scoped_judgments if j.label == FindingLabel.FALSE_POSITIVE)
    fn = sum(1 for j in scoped_judgments if j.label == FindingLabel.FALSE_NEGATIVE)
    uncertain = sum(1 for j in scoped_judgments if j.label == FindingLabel.UNCERTAIN)
    duplicate = sum(1 for j in scoped_judgments if j.label == FindingLabel.DUPLICATE)
    missed_critical = sum(
        1
        for j in scoped_judgments
        if j.label == FindingLabel.FALSE_NEGATIVE
        and (j.is_critical or (j.expected_defect_id in CRITICAL_DEFECT_IDS))
    )

    precision = tp / (tp + fp) if (tp + fp) > 0 else None
    precision_lower = (
        tp / (tp + fp + uncertain)
        if uncertain > 0 and (tp + fp + uncertain) > 0
        else None
    )
    precision_upper = (
        (tp + uncertain) / (tp + fp + uncertain)
        if uncertain > 0 and (tp + fp + uncertain) > 0
        else None
    )
    recall = tp_expected / (tp_expected + fn) if (tp_expected + fn) > 0 else None
    f1 = (
        (2 * precision * recall / (precision + recall))
        if (precision is not None and recall is not None and (precision + recall) > 0)
        else None
    )
    n_comp = counts[AttemptStatus.COMPLETED]
    findings_per_review = (tp + fp + uncertain) / n_comp if n_comp > 0 else None
    scheduled = len(all_case_ids)

    return ProviderScorecard(
        provider=provider,
        context_mode=context_mode.value,
        scheduled_cases=scheduled,
        completed_primary=n_comp,
        failed=counts[AttemptStatus.FAILED],
        quota_stopped=counts[AttemptStatus.QUOTA_STOPPED],
        timed_out=counts[AttemptStatus.TIMED_OUT],
        pending_manual_setup=counts[AttemptStatus.PENDING_MANUAL_SETUP],
        unattempted=counts[AttemptStatus.UNATTEMPTED],
        repeat_runs=repeat_count,
        completion_rate=(n_comp / scheduled) if scheduled > 0 else 0.0,
        tp=tp,
        fp=fp,
        fn=fn,
        uncertain=uncertain,
        duplicate=duplicate,
        missed_critical=missed_critical,
        precision=precision,
        precision_lower_bound=precision_lower,
        precision_upper_bound=precision_upper,
        recall=recall,
        f1=f1,
        findings_per_completed_review=findings_per_review,
        completed_case_ids=completed_ids,
    )


def build_provider_case_matrix(
    providers: list[str],
    case_ids: list[str],
    context_mode: ContextMode,
    attempts: list[ReviewAttempt],
    judgments: list[FindingJudgment],
) -> dict[str, dict[str, dict[str, Any]]]:
    """Build a provider-by-case cell matrix showing exact terminal outcome & finding counts."""
    matrix: dict[str, dict[str, dict[str, Any]]] = {}
    for p in providers:
        matrix[p] = {}
        for cid in case_ids:
            matching = [
                a
                for a in attempts
                if a.provider == p and a.case_id == cid and a.context_mode == context_mode
            ]
            att = select_primary_attempt(matching)
            repeats = [a for a in matching if a.run_kind == RunKind.REPEAT]
            if att is None:
                matrix[p][cid] = {
                    "status": AttemptStatus.UNATTEMPTED.value,
                    "repeats": len(repeats),
                    "tp": 0,
                    "fp": 0,
                    "fn": 0,
                    "uncertain": 0,
                }
                continue
            cell_j = [j for j in judgments if j.attempt_id == att.attempt_id]
            matrix[p][cid] = {
                "status": att.status.value,
                "attempt_id": att.attempt_id,
                "pr_ref": att.pr_ref,
                "repeats": len(repeats),
                "raw_findings": len(att.findings),
                "tp": sum(1 for j in cell_j if j.label == FindingLabel.TRUE_POSITIVE),
                "fp": sum(1 for j in cell_j if j.label == FindingLabel.FALSE_POSITIVE),
                "fn": sum(1 for j in cell_j if j.label == FindingLabel.FALSE_NEGATIVE),
                "uncertain": sum(1 for j in cell_j if j.label == FindingLabel.UNCERTAIN),
            }
    return matrix


def compute_shared_case_intersection(scorecards: list[ProviderScorecard]) -> list[str]:
    """Return sorted case IDs completed by every compared provider in the list."""
    active = [s for s in scorecards if s.completed_primary > 0]
    if not active:
        return []
    common = set(active[0].completed_case_ids)
    for s in active[1:]:
        common &= set(s.completed_case_ids)
    return sorted(common)


def load_judgments_file(store: BenchmarkStore, json_path: Path) -> int:
    """Load manually verified judgments from a JSON file into the store."""
    items = json.loads(Path(json_path).read_text(encoding="utf-8"))
    if not isinstance(items, list):
        raise ValueError("Judgments JSON must be an array of judgment objects.")
    count = 0
    for idx, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"Judgment entry #{idx} must be a JSON object.")
        judgment = FindingJudgment.from_dict(item)
        store.upsert_judgment(judgment)
        count += 1
    return count
