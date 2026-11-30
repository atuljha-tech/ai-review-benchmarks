"""Tests for case loading and anti-leakage context isolation."""

from pathlib import Path
import pytest

from benchmark.cases import (
    APP_ONLY_FILES,
    assert_no_leakage,
    build_isolated_input,
    load_cases,
)
from benchmark.models import ContextMode, IsolatedReviewInput

ROOT = Path(__file__).resolve().parents[1]


def test_load_cases_and_isolation():
    cases = load_cases(ROOT)
    assert [c.case_id for c in cases] == ["01", "02", "03", "04", "05", "06", "07", "08"]

    for case in cases:
        payload = build_isolated_input(case, ContextMode.CODE_ONLY, repo_root=ROOT)
        assert set(payload.base_files.keys()) == set(APP_ONLY_FILES)
        assert "Deployment Snapshot" not in payload.body
        assert "TRUE_POSITIVE" not in payload.diff

        if case.has_snapshot:
            snap_payload = build_isolated_input(case, ContextMode.WITH_SNAPSHOT, repo_root=ROOT)
            assert "## Deployment Snapshot" in snap_payload.body
        else:
            with pytest.raises(ValueError):
                build_isolated_input(case, ContextMode.WITH_SNAPSHOT, repo_root=ROOT)


def test_leakage_guardrail_rejects_hidden_files_and_markers():
    bad_file = IsolatedReviewInput(
        case_id="01",
        title="Test",
        body="Body",
        diff="",
        base_sha="a",
        head_sha="b",
        context_mode=ContextMode.CODE_ONLY,
        base_files={"docs/protocol.md": "secret"},
    )
    with pytest.raises(AssertionError):
        assert_no_leakage(bad_file)

    bad_marker = IsolatedReviewInput(
        case_id="01",
        title="Test",
        body="See answer key here",
        diff="",
        base_sha="a",
        head_sha="b",
        context_mode=ContextMode.CODE_ONLY,
        base_files={"reports.py": "pass"},
    )
    with pytest.raises(AssertionError):
        assert_no_leakage(bad_marker)
