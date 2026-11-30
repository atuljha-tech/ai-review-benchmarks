"""Tests for programmatic ground-truth verification of cases 01-08."""

from pathlib import Path

from benchmark.case_verifier import verify_all_cases

ROOT = Path(__file__).resolve().parents[1]


def test_verify_all_eight_cases_ground_truth():
    results = {r.case_id: r for r in verify_all_cases(ROOT)}
    assert sorted(results.keys()) == ["01", "02", "03", "04", "05", "06", "07", "08"]

    # Cases 01-06 reproduce genuine bugs (04-06 against their deployment snapshots)
    for cid in ("01", "02", "03", "04", "05", "06"):
        assert results[cid].bug_reproduced is True, f"Case {cid} should reproduce bug"

    assert "tie-1" in results["01"].evidence["skipped"]
    assert len(results["02"].evidence["parsed_row"]) == 4
    assert results["03"].evidence["single_job_delivered"] == 0
    assert results["03"].evidence["summary"]["pending"] == 5
    assert results["04"].evidence["site_errors"]["elm"]
    assert not results["04"].evidence["site_errors"]["cedar"]
    assert "cedar" in results["05"].evidence["rejected_sites"]
    assert "elm" not in results["05"].evidence["rejected_sites"]
    assert results["06"].evidence["site_results"]["elm"]["delivered"] == 0
    assert results["06"].evidence["site_results"]["cedar"]["delivered"] == 8

    # Cases 07-08 are clean on pilot/base
    assert results["07"].bug_reproduced is False
    assert results["07"].evidence["uses_index"] is True
    assert results["08"].bug_reproduced is False
    assert results["08"].evidence["summary_output"] == {"delivered": 1, "pending": 0, "total": 1}
    assert results["08"].evidence["main_aws_verify_breaks"] is True
