"""Tests for scoring math, denominators, matrix, shared-case slices, and reports."""

import json
from pathlib import Path

from benchmark.models import (
    AttemptStatus,
    ContextMode,
    FindingJudgment,
    FindingLabel,
    ReviewAttempt,
    RunKind,
    make_idempotency_key,
)
from benchmark.report import generate_reports
from benchmark.scoring import (
    build_provider_case_matrix,
    compute_provider_scorecard,
    compute_shared_case_intersection,
)
from benchmark.storage import BenchmarkStore


def _att(
    provider: str,
    case_id: str,
    status: AttemptStatus,
    run_kind: RunKind = RunKind.PRIMARY,
    base_sha: str = "b",
    head_sha: str = "h",
    attempt_id: str | None = None,
) -> ReviewAttempt:
    rep = 1 if run_kind == RunKind.REPEAT else 0
    return ReviewAttempt(
        attempt_id=attempt_id or f"{provider}-{case_id}-{run_kind.value}",
        idempotency_key=make_idempotency_key(provider, case_id, base_sha, head_sha, ContextMode.CODE_ONLY, run_kind, rep),
        run_id="r1",
        provider=provider,
        case_id=case_id,
        context_mode=ContextMode.CODE_ONLY,
        base_sha=base_sha,
        head_sha=head_sha,
        pr_ref=f"r#{case_id}",
        trigger="test",
        provider_model_or_plan="m",
        run_kind=run_kind,
        repeat_index=rep,
        retry_count=0,
        started_at="2026-12-01T00:00:00Z",
        completed_at="2026-12-01T00:01:00Z",
        status=status,
    )


def test_scoring_denominators_duplicates_and_shared_intersection(tmp_path: Path):
    store = BenchmarkStore(tmp_path / "bench.sqlite")
    attempts = [
        _att("pA", "01", AttemptStatus.COMPLETED),
        _att("pA", "02", AttemptStatus.COMPLETED),
        _att("pA", "03", AttemptStatus.QUOTA_STOPPED),
        _att("pA", "01", AttemptStatus.COMPLETED, RunKind.REPEAT),
        _att("pB", "01", AttemptStatus.COMPLETED),
        _att("pB", "02", AttemptStatus.FAILED),
        _att("pB", "03", AttemptStatus.TIMED_OUT),
    ]
    for a in attempts:
        store.upsert_attempt(a)

    judgments = [
        FindingJudgment("j1", "pA-01-primary", "pA", "01", ContextMode.CODE_ONLY, "f1", "DEF-01", FindingLabel.TRUE_POSITIVE, "ok", "test"),
        FindingJudgment("j2", "pA-01-primary", "pA", "01", ContextMode.CODE_ONLY, "f2", "DEF-01", FindingLabel.DUPLICATE, "dup", "test"),
        FindingJudgment("j3", "pA-02-primary", "pA", "02", ContextMode.CODE_ONLY, "f3", None, FindingLabel.FALSE_POSITIVE, "fp", "test"),
        FindingJudgment("j4", "pA-02-primary", "pA", "02", ContextMode.CODE_ONLY, None, "DEF-02", FindingLabel.FALSE_NEGATIVE, "fn", "test"),
        FindingJudgment("j5", "pB-01-primary", "pB", "01", ContextMode.CODE_ONLY, None, "DEF-01", FindingLabel.FALSE_NEGATIVE, "missed crit", "test", is_critical=True),
    ]
    for j in judgments:
        store.upsert_judgment(j)

    sc_a = compute_provider_scorecard("pA", ContextMode.CODE_ONLY, ["01", "02", "03", "04"], attempts, judgments)
    sc_b = compute_provider_scorecard("pB", ContextMode.CODE_ONLY, ["01", "02", "03", "04"], attempts, judgments)

    assert sc_a.completed_primary == 2
    assert sc_a.scheduled_cases == 4
    assert sc_a.quota_stopped == 1
    assert sc_a.unattempted == 1
    assert sc_a.repeat_runs == 1
    assert sc_a.tp == 1 and sc_a.fp == 1 and sc_a.fn == 1 and sc_a.duplicate == 1
    assert sc_a.precision == 0.5
    assert sc_a.recall == 0.5
    assert sc_a.f1 == 0.5

    assert sc_b.timed_out == 1
    assert sc_b.unattempted == 1
    assert sc_b.missed_critical == 1
    assert compute_shared_case_intersection([sc_a, sc_b]) == ["01"]

    matrix = build_provider_case_matrix(["pA", "pB"], ["01", "02", "03", "04"], ContextMode.CODE_ONLY, attempts, judgments)
    assert matrix["pA"]["03"]["status"] == "quota_stopped"
    assert matrix["pA"]["04"]["status"] == "unattempted"
    assert matrix["pA"]["01"]["repeats"] == 1
    assert matrix["pB"]["03"]["status"] == "timed_out"

    paths = generate_reports(store, tmp_path / "out", ["pA", "pB"], ["01", "02", "03", "04"])
    assert all(p.exists() for p in paths.values())
    summary = json.loads(paths["summary_json"].read_text(encoding="utf-8"))
    assert summary["shared_completed_cases"] == ["01"]
    md = paths["markdown"].read_text(encoding="utf-8")
    assert "| Timeout | Setup | Unattempted |" in md
    assert "| pB | 1/4 (25.0%) | 1 | 0 | 1 | 0 | 1 |" in md


def test_unexpected_tp_does_not_inflate_recall_and_subset_excludes_other_repeats():
    attempts = [
        _att("p1", "01", AttemptStatus.COMPLETED),
        _att("p1", "02", AttemptStatus.COMPLETED),
        _att("p1", "01", AttemptStatus.COMPLETED, RunKind.REPEAT),
    ]
    judgments = [
        # Unanticipated valid defect (expected_defect_id is None)
        FindingJudgment("j1", "p1-01-primary", "p1", "01", ContextMode.CODE_ONLY, "f1", None, FindingLabel.TRUE_POSITIVE, "extra bug", "test"),
        # Missed expected defect on case 01
        FindingJudgment("j2", "p1-01-primary", "p1", "01", ContextMode.CODE_ONLY, None, "DEF-01", FindingLabel.FALSE_NEGATIVE, "missed", "test"),
        # Caught expected defect on case 02
        FindingJudgment("j3", "p1-02-primary", "p1", "02", ContextMode.CODE_ONLY, "f2", "DEF-02", FindingLabel.TRUE_POSITIVE, "caught", "test"),
    ]

    sc_all = compute_provider_scorecard("p1", ContextMode.CODE_ONLY, ["01", "02"], attempts, judgments)
    assert sc_all.tp == 2
    assert sc_all.fn == 1
    assert sc_all.precision == 1.0
    # Recall must use tp_expected=1, fn=1 -> 0.5 (not 2/3)
    assert sc_all.recall == 0.5
    assert sc_all.repeat_runs == 1

    # Subset scorecard excluding case 01 must NOT count case 01's repeat run
    sc_subset = compute_provider_scorecard("p1", ContextMode.CODE_ONLY, ["02"], attempts, judgments)
    assert sc_subset.repeat_runs == 0


def test_scorecard_and_matrix_use_same_primary_attempt_selection():
    # Completed attempt followed by a later failed attempt on a different head SHA
    attempts = [
        _att("p1", "01", AttemptStatus.COMPLETED, base_sha="b1", head_sha="h1", attempt_id="p1-01-ok"),
        _att("p1", "01", AttemptStatus.FAILED, base_sha="b1", head_sha="h2", attempt_id="p1-01-fail"),
    ]
    sc = compute_provider_scorecard("p1", ContextMode.CODE_ONLY, ["01"], attempts, [])
    matrix = build_provider_case_matrix(["p1"], ["01"], ContextMode.CODE_ONLY, attempts, [])
    assert sc.completed_primary == 1
    assert sc.failed == 0
    assert matrix["p1"]["01"]["status"] == "completed"
    assert matrix["p1"]["01"]["attempt_id"] == "p1-01-ok"


def test_precision_sensitivity_bounds_computed_and_reported(tmp_path: Path):
    store = BenchmarkStore(tmp_path / "bench.sqlite")
    att = _att("p1", "01", AttemptStatus.COMPLETED)
    store.upsert_attempt(att)
    judgments = [
        FindingJudgment("j1", att.attempt_id, "p1", "01", ContextMode.CODE_ONLY, "f1", "DEF-01", FindingLabel.TRUE_POSITIVE, "ok", "ev"),
        FindingJudgment("j2", att.attempt_id, "p1", "01", ContextMode.CODE_ONLY, "f2", None, FindingLabel.FALSE_POSITIVE, "fp", "ev"),
        FindingJudgment("j3", att.attempt_id, "p1", "01", ContextMode.CODE_ONLY, "f3", None, FindingLabel.UNCERTAIN, "unc", "ev"),
    ]
    for j in judgments:
        store.upsert_judgment(j)

    sc = compute_provider_scorecard("p1", ContextMode.CODE_ONLY, ["01"], [att], judgments)
    assert sc.precision == 0.5
    assert round(sc.precision_lower_bound or 0.0, 4) == round(1 / 3, 4)
    assert round(sc.precision_upper_bound or 0.0, 4) == round(2 / 3, 4)

    paths = generate_reports(store, tmp_path / "out", ["p1"], ["01"])
    md = paths["markdown"].read_text(encoding="utf-8")
    assert "PrecBounds" in md
    assert "[0.333, 0.667]" in md
