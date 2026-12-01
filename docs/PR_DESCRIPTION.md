# Pull Request: Reproducible AI Code-Review Benchmark Harness

## Problem

The starter repository supplies `reports.py`, `console.py`, eight review cases (`01`–`08`), and an AWS Lambda fixture, but lacks:
1. A modular runner to execute multiple independent AI code reviewers against identical, isolated code changes without leaking answer keys or sibling reviews.
2. Persistent run tracking with idempotency, retry/quota handling, and interrupted-run recovery.
3. Programmatic ground-truth verification and denominator-aware scoring (precision, recall, F1, completion rate, and provider-by-case matrix).

## Why This Matters

Without strict context isolation, retry deduplication, and executable verification of findings, AI code-review benchmarks either leak grading notes to hosted apps or conflate failed/quota-stopped runs with quiet approvals.

## Architecture & Design Decisions

- **Strict Isolation (`benchmark/cases.py`, `benchmark/github_provision.py`):** Per-provider private GitHub repositories are seeded exclusively from `pilot/base` and `pilot/01..08` branches. `assert_no_leakage()` blocks non-app files and grading markers from entering prompts or payloads.
- **Modular Provider Interface (`benchmark/providers/`):** `ReviewerProvider` (`base.py`) decouples execution from storage and scoring. Includes `GitHubPRReviewerProvider` (Proofline, CodeRabbit, Greptile), `ProoflineCLIProvider`, `CodeRabbitCLIProvider`, `LLMAPIReviewerProvider` (BYOK API backends), and `import_github_review_json`.
- **Resilient Persistence (`benchmark/storage.py`, `benchmark/runner.py`):** SQLite (`benchmark_runs`, `review_attempts`, `finding_judgments`) + raw JSON artifacts under `results/raw/`. Deterministic `idempotency_key` deduplicates webhook/poll retries, `resume` skips terminal primary attempts, and `QUOTA_STOPPED` halts remaining cases for the exhausted provider without losing completed work.
- **Pre-Registered Protocol & Verification (`docs/protocol.md`, `benchmark/case_verifier.py`, `benchmark/scoring.py`):** Locks ground-truth defect definitions and scoring rules upfront, verifies all 8 cases programmatically against SQLite, excludes `DUPLICATE` findings from inflating TP/FP, and reports explicit denominators everywhere.

## What Was Implemented

- `benchmark/` package (`models.py`, `cases.py`, `case_verifier.py`, `storage.py`, `github_provision.py`, `runner.py`, `scoring.py`, `report.py`, `cli.py`, and `providers/`)
- `tests/` suite (`test_cases_verification.py`, `test_isolation.py`, `test_providers.py`, `test_storage_recovery.py`, `test_scoring_and_report.py`, `test_aws_deploy.py`)
- Updated `.github/workflows/check.yml` to run both starter `aws/deploy.py` checks and `pytest` + `verify-cases`
- Documentation: `docs/protocol.md`, `docs/add_provider.md`, `docs/BENCHMARK_REPORT.md`, `docs/VIDEO_SCRIPT.md`, updated `README.md`, `pyproject.toml`

## How It Was Tested & Verified

- `python3 -m pytest -v` (42 passed)
- `python3 -m benchmark.cli verify-cases` (programmatic SQLite reproductions of Cases `01`–`08`)
- `python3 aws/deploy.py package --output /tmp/review-bench-stack.json && python3 aws/deploy.py smoke --template /tmp/review-bench-stack.json`
- CI check run on this PR (`.github/workflows/check.yml`)
- Proofline PR #1 self-review findings audited and addressed across commits `9c296c7`, `fa761d7`, `da9d2e7`, and follow-up fixes

## How to Reproduce

```sh
python3 -m pip install -e ".[dev]"
python3 -m pytest -v
python3 -m benchmark.cli verify-cases
python3 -m benchmark.cli providers
```

## Remaining / External Steps

- Live Proofline / CodeRabbit / Greptile isolated repo PR runs (awaiting `GITHUB_TOKEN`, per-provider repo provisioning, and GitHub App / API credentials)
- Live AWS OIDC deployment receipt (`.github/workflows/aws.yml` / `aws/deploy.py deploy`)
