"""Tests for persistence, webhook deduplication, interrupted-run recovery, and repeats."""

from pathlib import Path
import pytest

from benchmark.cli import main as cli_main

from benchmark.models import (
    AttemptStatus,
    ContextMode,
    ExtractedFinding,
    FindingJudgment,
    FindingLabel,
    IsolatedReviewInput,
    ReviewAttempt,
    RunKind,
    make_idempotency_key,
)
from benchmark.providers.base import AttemptContext, ProviderReadiness, ReviewerProvider
from benchmark.runner import execute_benchmark
from benchmark.storage import BenchmarkStore

ROOT = Path(__file__).resolve().parents[1]


class _FlakyOrQuotaProvider(ReviewerProvider):
    integration_type = "test_stub"

    def __init__(self, name: str, outcomes: dict[str, AttemptStatus]) -> None:
        self.name = name
        self.outcomes = outcomes
        self.calls: list[str] = []

    def check_readiness(self) -> ProviderReadiness:
        return ProviderReadiness(self.name, True, self.integration_type, "ready")

    def run_review(self, review_input: IsolatedReviewInput, ctx: AttemptContext) -> ReviewAttempt:
        self.calls.append(review_input.case_id)
        status = self.outcomes[review_input.case_id]
        idem = make_idempotency_key(
            self.name,
            review_input.case_id,
            review_input.base_sha,
            review_input.head_sha,
            review_input.context_mode,
            ctx.run_kind,
            ctx.repeat_index,
        )
        return ReviewAttempt(
            attempt_id=f"att-{idem[:10]}",
            idempotency_key=idem,
            run_id=ctx.run_id,
            provider=self.name,
            case_id=review_input.case_id,
            context_mode=review_input.context_mode,
            base_sha=review_input.base_sha,
            head_sha=review_input.head_sha,
            pr_ref=f"test#{review_input.case_id}",
            trigger="test",
            provider_model_or_plan="test-v1",
            run_kind=ctx.run_kind,
            repeat_index=ctx.repeat_index,
            retry_count=0,
            started_at="2026-12-01T00:00:00Z",
            completed_at="2026-12-01T00:00:01Z",
            status=status,
            raw_response={"case": review_input.case_id},
            findings=[
                ExtractedFinding("f1", "reports.py", 10, "high", "Bug", "Details")
            ]
            if status == AttemptStatus.COMPLETED
            else [],
        )


def test_idempotent_upsert_and_resume_recovery(tmp_path: Path):
    store = BenchmarkStore(tmp_path / "bench.sqlite")
    # Simulate interrupted run: case 01 completed, case 02 failed transiently, case 03 unattempted
    prov_initial = _FlakyOrQuotaProvider(
        "p1",
        {"01": AttemptStatus.COMPLETED, "02": AttemptStatus.FAILED, "03": AttemptStatus.COMPLETED},
    )
    first = execute_benchmark(
        repo_root=ROOT,
        store=store,
        run_id="run-1",
        provider_names=["p1"],
        case_ids=["01", "02"],
        providers_override={"p1": prov_initial},
    )
    assert first.executed == 2
    assert prov_initial.calls == ["01", "02"]

    # Now resume with 01-03: 01 is skipped (already completed), 02 is retried, 03 is executed
    prov_resume = _FlakyOrQuotaProvider(
        "p1",
        {"01": AttemptStatus.COMPLETED, "02": AttemptStatus.COMPLETED, "03": AttemptStatus.COMPLETED},
    )
    resumed = execute_benchmark(
        repo_root=ROOT,
        store=store,
        run_id="run-1",
        provider_names=["p1"],
        case_ids=["01", "02", "03"],
        providers_override={"p1": prov_resume},
    )
    assert resumed.skipped_existing == 1
    assert resumed.executed == 2
    assert prov_resume.calls == ["02", "03"]

    # Explicit repeat run creates separate repeat_index=1 without overwriting primary
    rep = execute_benchmark(
        repo_root=ROOT,
        store=store,
        run_id="run-1-rep",
        provider_names=["p1"],
        case_ids=["01"],
        repeat=True,
        providers_override={"p1": prov_resume},
    )
    assert rep.executed == 1
    all_att = store.list_attempts(provider="p1")
    assert len([a for a in all_att if a.case_id == "01" and a.run_kind == RunKind.PRIMARY]) == 1
    assert len([a for a in all_att if a.case_id == "01" and a.run_kind == RunKind.REPEAT]) == 1
    assert Path(all_att[0].raw_response_path).exists()


def test_quota_stop_halts_remaining_cases_for_provider(tmp_path: Path):
    store = BenchmarkStore(tmp_path / "bench.sqlite")
    prov = _FlakyOrQuotaProvider(
        "p_quota",
        {"01": AttemptStatus.COMPLETED, "02": AttemptStatus.QUOTA_STOPPED, "03": AttemptStatus.COMPLETED},
    )
    summary = execute_benchmark(
        repo_root=ROOT,
        store=store,
        run_id="run-q",
        provider_names=["p_quota"],
        case_ids=["01", "02", "03"],
        providers_override={"p_quota": prov},
    )
    assert summary.quota_halted_providers == ["p_quota"]
    assert prov.calls == ["01", "02"]


def test_upsert_attempt_retry_returns_persisted_attempt_id(tmp_path: Path):
    store = BenchmarkStore(tmp_path / "bench.sqlite")
    idem = make_idempotency_key("p1", "01", "b", "h", ContextMode.CODE_ONLY, RunKind.PRIMARY, 0)
    failed = ReviewAttempt(
        attempt_id="orig-attempt-id",
        idempotency_key=idem,
        run_id="run-1",
        provider="p1",
        case_id="01",
        context_mode=ContextMode.CODE_ONLY,
        base_sha="b",
        head_sha="h",
        pr_ref="r#1",
        trigger="cli",
        provider_model_or_plan="m",
        run_kind=RunKind.PRIMARY,
        repeat_index=0,
        retry_count=0,
        started_at="2026-12-01T00:00:00Z",
        completed_at="2026-12-01T00:00:01Z",
        status=AttemptStatus.FAILED,
        error="boom",
    )
    saved_first = store.upsert_attempt(failed)
    assert saved_first.attempt_id == "orig-attempt-id"

    retried = ReviewAttempt(
        attempt_id="new-unsaved-id",
        idempotency_key=idem,
        run_id="run-2",
        provider="p1",
        case_id="01",
        context_mode=ContextMode.CODE_ONLY,
        base_sha="b",
        head_sha="h",
        pr_ref="r#1",
        trigger="cli",
        provider_model_or_plan="m",
        run_kind=RunKind.PRIMARY,
        repeat_index=0,
        retry_count=1,
        started_at="2026-12-01T00:01:00Z",
        completed_at="2026-12-01T00:01:05Z",
        status=AttemptStatus.COMPLETED,
    )
    saved_second = store.upsert_attempt(retried)
    assert saved_second.attempt_id == "orig-attempt-id"
    assert saved_second.status == AttemptStatus.COMPLETED
    assert store.get_by_idempotency_key(idem).attempt_id == "orig-attempt-id"


def test_save_raw_artifact_blocks_path_traversal(tmp_path: Path):
    store = BenchmarkStore(tmp_path / "bench.sqlite")
    bad_attempt = ReviewAttempt(
        attempt_id="a1",
        idempotency_key="k1",
        run_id="../escape",
        provider="p1",
        case_id="01",
        context_mode=ContextMode.CODE_ONLY,
        base_sha="b",
        head_sha="h",
        pr_ref="r#1",
        trigger="manual_import",
        provider_model_or_plan="m",
        run_kind=RunKind.PRIMARY,
        repeat_index=0,
        retry_count=0,
        started_at="2026-12-01T00:00:00Z",
        completed_at="2026-12-01T00:00:01Z",
        status=AttemptStatus.COMPLETED,
        raw_response={"ok": True},
    )
    with pytest.raises(ValueError, match="Unsafe path component"):
        store.save_raw_artifact(bad_attempt)
    assert not (tmp_path / "escape").exists()

    bad_provider = ReviewAttempt(
        attempt_id="a2",
        idempotency_key="k2",
        run_id="run-1",
        provider="../../evil",
        case_id="01",
        context_mode=ContextMode.CODE_ONLY,
        base_sha="b",
        head_sha="h",
        pr_ref="r#1",
        trigger="manual_import",
        provider_model_or_plan="m",
        run_kind=RunKind.PRIMARY,
        repeat_index=0,
        retry_count=0,
        started_at="2026-12-01T00:00:00Z",
        completed_at="2026-12-01T00:00:01Z",
        status=AttemptStatus.COMPLETED,
        raw_response={"ok": True},
    )
    with pytest.raises(ValueError, match="Unsafe path component"):
        store.save_raw_artifact(bad_provider)


def test_execute_benchmark_rejects_unknown_case_ids_and_cli_ignores_trailing_comma(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    store = BenchmarkStore(tmp_path / "bench.sqlite")
    prov = _FlakyOrQuotaProvider("p1", {"01": AttemptStatus.COMPLETED})

    with pytest.raises(ValueError, match="Unknown case ID"):
        execute_benchmark(
            repo_root=ROOT,
            store=store,
            run_id="bad-run",
            provider_names=["p1"],
            case_ids=["99"],
            providers_override={"p1": prov},
        )
    assert store.get_run("bad-run") is None

    # Trailing comma in CLI --cases must ignore blank segment rather than passing "" -> "00"
    rc = cli_main(
        [
            "--root",
            str(ROOT),
            "--db",
            str(tmp_path / "cli.sqlite"),
            "run",
            "--run-id",
            "cli-trailing",
            "--providers",
            "openai_reviewer",
            "--cases",
            "01,",
        ]
    )
    assert rc == 0
    cli_store = BenchmarkStore(tmp_path / "cli.sqlite")
    run_meta = cli_store.get_run("cli-trailing")
    assert run_meta is not None
    assert run_meta["config"]["cases"] == ["01"]

    # Blank-only --cases "," must fail cleanly with exit code 1
    rc_empty = cli_main(
        [
            "--root",
            str(ROOT),
            "--db",
            str(tmp_path / "cli.sqlite"),
            "run",
            "--run-id",
            "cli-empty",
            "--providers",
            "openai_reviewer",
            "--cases",
            ",",
        ]
    )
    assert rc_empty == 1

    # Blank --cases in report must also fail cleanly instead of generating a 0-case report
    rc_report_empty = cli_main(
        [
            "--root",
            str(ROOT),
            "--db",
            str(tmp_path / "cli.sqlite"),
            "report",
            "--providers",
            "openai_reviewer",
            "--cases",
            "",
        ]
    )
    assert rc_report_empty == 1


def test_surrogate_finding_and_judgment_upsert_links_and_unknown_provider(tmp_path: Path):
    store = BenchmarkStore(tmp_path / "bench.sqlite")
    # Unpaired UTF-16 surrogate in finding must serialize safely without UnicodeEncodeError
    surrogate_attempt = ReviewAttempt(
        attempt_id="a-surrogate",
        idempotency_key="k-surrogate",
        run_id="run-surr",
        provider="proofline_cli",
        case_id="01",
        context_mode=ContextMode.CODE_ONLY,
        base_sha="b",
        head_sha="h",
        pr_ref="cli:01",
        trigger="cli",
        provider_model_or_plan="m",
        run_kind=RunKind.PRIMARY,
        repeat_index=0,
        retry_count=0,
        started_at="2026-12-01T00:00:00Z",
        completed_at="2026-12-01T00:00:01Z",
        status=AttemptStatus.COMPLETED,
        raw_response={"text": "bad\ud800surrogate"},
        findings=[ExtractedFinding("f1", "reports.py", 1, "high", "bad\ud800sum", "bad\ud800raw")],
    )
    saved = store.upsert_attempt(surrogate_attempt)
    assert saved.attempt_id == "a-surrogate"

    # Re-importing a judgment must update finding_id and expected_defect_id too
    j1 = FindingJudgment(
        judgment_id="j-reimport",
        attempt_id="a-surrogate",
        provider="proofline_cli",
        case_id="01",
        context_mode=ContextMode.CODE_ONLY,
        finding_id="f-old",
        expected_defect_id=None,
        label=FindingLabel.UNCERTAIN,
        rationale="initial",
        verification_evidence="ev1",
    )
    store.upsert_judgment(j1)
    j2 = FindingJudgment(
        judgment_id="j-reimport",
        attempt_id="a-surrogate",
        provider="proofline_cli",
        case_id="01",
        context_mode=ContextMode.CODE_ONLY,
        finding_id="f1",
        expected_defect_id="DEF-01",
        label=FindingLabel.TRUE_POSITIVE,
        rationale="corrected",
        verification_evidence="ev2",
    )
    store.upsert_judgment(j2)
    stored_j = store.list_judgments("proofline_cli")[0]
    assert stored_j.finding_id == "f1"
    assert stored_j.expected_defect_id == "DEF-01"
    assert stored_j.label == FindingLabel.TRUE_POSITIVE

    # Unknown provider must fail BEFORE creating a run record in SQLite
    with pytest.raises(KeyError, match="Unknown provider"):
        execute_benchmark(
            repo_root=ROOT,
            store=store,
            run_id="bad-provider-run",
            provider_names=["nonexistent_provider"],
            case_ids=["01"],
        )
    assert store.get_run("bad-provider-run") is None


def test_cli_rejects_blank_providers_and_object_judgments_and_resume_skips_completed_repeats(tmp_path: Path):
    db_path = tmp_path / "cli.sqlite"

    # Blank --providers in report and run must fail cleanly
    assert (
        cli_main(
            [
                "--root",
                str(ROOT),
                "--db",
                str(db_path),
                "report",
                "--providers",
                " , ",
            ]
        )
        == 1
    )
    assert (
        cli_main(
            [
                "--root",
                str(ROOT),
                "--db",
                str(db_path),
                "run",
                "--run-id",
                "blank-prov",
                "--providers",
                "",
            ]
        )
        == 1
    )

    # JSON object root in score command must fail cleanly with exit code 1
    bad_judgments = tmp_path / "obj.json"
    bad_judgments.write_text('{"k": "v"}', encoding="utf-8")
    assert (
        cli_main(
            [
                "--root",
                str(ROOT),
                "--db",
                str(db_path),
                "score",
                "--judgments",
                str(bad_judgments),
            ]
        )
        == 1
    )

    # Resuming an interrupted repeat run must skip already-completed repeats in the same run_id
    store = BenchmarkStore(db_path)
    prov1 = _FlakyOrQuotaProvider(
        "p_rep",
        {"01": AttemptStatus.COMPLETED, "02": AttemptStatus.FAILED},
    )
    first = execute_benchmark(
        repo_root=ROOT,
        store=store,
        run_id="rep-run-1",
        provider_names=["p_rep"],
        case_ids=["01", "02"],
        repeat=True,
        providers_override={"p_rep": prov1},
    )
    assert first.executed == 2
    assert prov1.calls == ["01", "02"]

    prov2 = _FlakyOrQuotaProvider(
        "p_rep",
        {"01": AttemptStatus.COMPLETED, "02": AttemptStatus.COMPLETED},
    )
    resumed = execute_benchmark(
        repo_root=ROOT,
        store=store,
        run_id="rep-run-1",
        provider_names=["p_rep"],
        case_ids=["01", "02"],
        repeat=True,
        providers_override={"p_rep": prov2},
        resuming=True,
    )
    assert resumed.skipped_existing == 1
    assert resumed.executed == 1
    assert prov2.calls == ["02"]
