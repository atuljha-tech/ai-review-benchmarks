# AI Review Benchmark — Engineering Report

> **Evidence Integrity Notice:** Every result marked **VERIFIED** below was directly executed and observed in this repository. External hosted provider runs, live GitHub PRs, and live AWS CloudFormation deployments require user account credentials and GitHub App authorizations and are explicitly marked **PENDING EXTERNAL EXECUTION** rather than estimated or fabricated.

---

## 1. Executive Summary

We built a reproducible Python 3.10+ benchmarking harness (`benchmark/`) atop the `prooflinedev/ai-review-benchmarks` starter to evaluate independent AI pull-request reviewers under controlled, leakage-free conditions. All eight review cases (`01`–`08`) were verified programmatically against `pilot/base` (Python 3.11.9, SQLite 3.37.0), confirming 3 code-only bugs (`01`–`03`), 3 deployment-context bugs (`04`–`06` when paired with `evidence.md`), and 2 clean changes (`07`–`08` on `pilot/base`, while noting `08` breaks `aws/deploy.py:verify_response` on `main`). Automated tests (`python3 -m pytest -v`) and local AWS Lambda packaging/smoke verification pass. Live provider runs and Proofline self-review await GitHub repository creation and provider App/API credentials.

## 2. Problem Statement

Comparing AI code reviewers fairly requires solving four failure modes common in ad-hoc evaluations:
1. **Context leakage:** Reviewers installed on a benchmark repo can read answer keys, other reviewers' comments, or CI failures.
2. **Hidden denominators:** Reporting only "bugs found" hides timeouts, quota stops, and partial coverage.
3. **Unverified grading:** Keyword matching rewards plausible-sounding false alarms on safe changes (e.g., Cases 07–08) or misses subtle data-loss bugs (e.g., Case 01).
4. **Non-reproducible runs:** Webhook retries, interrupted batches, and drifting base commits corrupt comparisons.

## 3. Benchmark Architecture

- `benchmark/models.py`: Typed `ReviewAttempt`, `ExtractedFinding`, `FindingJudgment`, and deterministic `idempotency_key` (`SHA-256` over provider, case, base/head SHAs, context mode, run kind, repeat index).
- `benchmark/cases.py`: Loads `cases/01..08`, resolves pinned `pilot/base` and `pilot/01..08` SHAs, and enforces `APP_ONLY_FILES` + `FORBIDDEN_PROMPT_MARKERS` checks via `assert_no_leakage()`.
- `benchmark/case_verifier.py`: Deterministic Python + SQLite reproductions for Cases `01`–`08`.
- `benchmark/storage.py`: SQLite store (`benchmark_runs`, `review_attempts`, `finding_judgments`) + raw JSON preservation under `results/raw/<run_id>/`.
- `benchmark/providers/`: Modular `ReviewerProvider` ABC (`base.py`), `GitHubPRReviewerProvider` (`github_pr.py`), `ProoflineCLIProvider` (`proofline_cli.py`), `CodeRabbitCLIProvider` (`coderabbit_cli.py`), `LLMAPIReviewerProvider` (`llm_reviewer.py`), `import_github_review_json` (`manual_import.py`), and `registry.py`.
- `benchmark/github_provision.py`: Provisions per-provider private repositories containing **only** `pilot/base` and `pilot/01..08` branches.
- `benchmark/runner.py`: Batch runner with bounded exponential backoff, quota-stop halting, and `resume` recovery.
- `benchmark/scoring.py` & `benchmark/report.py`: Precision, Recall, F1, completion rate, missed criticals, shared-case intersections, and JSON/CSV/Markdown report generation.

## 4. Reviewer Selection & Integration Methodology

| Provider | Integration Method | Private Repo Free Allowance | Status in Environment |
| --- | --- | --- | --- |
| `proofline` | GitHub App (`GitHubPRReviewerProvider`) / `proofline_cli` | Hosted review credit / public free | **PENDING_MANUAL_SETUP** (`GITHUB_TOKEN` + `PROOFLINE_BENCH_REPO` or `proofline` CLI login required) |
| `coderabbit` | GitHub App (`GitHubPRReviewerProvider`) / `coderabbit_cli` | 14-day private repo trial | **PENDING_MANUAL_SETUP** (`GITHUB_TOKEN` + `CODERABBIT_BENCH_REPO` required) |
| `greptile` | GitHub App (`GitHubPRReviewerProvider`) | Free Starter (50 credits/mo, 1 dev, unlimited private repos) | **PENDING_MANUAL_SETUP** (`GITHUB_TOKEN` + `GREPTILE_BENCH_REPO` required) |
| `groq_reviewer` / `openai_reviewer` / `anthropic_reviewer` / `gemini_reviewer` | Direct HTTP API (`LLMAPIReviewerProvider`) | Provider API key / free tier | **PENDING_MANUAL_SETUP** (respective `*_API_KEY` env var required) |

*Note:* We explicitly tested `github_pr.py` and `llm_reviewer.py` request/retry/quota-detection/parsing paths via `httpx.MockTransport` in `tests/test_providers.py`, and did **not** fabricate live API responses.

## 5. Experimental Protocol

Frozen prior to collecting any reviewer outputs in [docs/protocol.md](protocol.md):
- Identical pinned `pilot/base` (`9b5ac64`) and `pilot/01..08` commits per provider.
- Separate private GitHub repositories per GitHub App provider so bots cannot observe sibling runs or grading notes.
- Two explicit context conditions: `code_only` (cases `01`–`08`) and `with_snapshot` (cases `04`–`06` with verbatim `evidence.md`).
- Only the first completed review counts as `primary`; webhook retries deduplicate on `idempotency_key`; explicit reruns record `run_kind=repeat`.

## 6. Review-Case Descriptions & Programmatic Ground Truth (VERIFIED)

All 8 cases were executed via `python3 -m benchmark.cli verify-cases`:

| Case | Title | Programmatically Verified Outcome |
| --- | --- | --- |
| `01` | Page report history by scheduled time | **BUG (Critical):** `tie-1` at `scheduled_at=200` silently skipped across `limit=2` page boundary due to `WHERE scheduled_at < ?`. |
| `02` | Stream the report export | **BUG (High):** Unescaped comma in `'Weekly, "Q4" orders'` splits into 4 CSV columns instead of 3. |
| `03` | Batch queued deliveries | **BUG (Critical):** 1 due job delivers `0`; 25 due jobs deliver `20` and leave `5` pending (`range(0, len(jobs) - 19, 20)`). |
| `04` | Retire the legacy delivery column | **BUG in `with_snapshot` (Critical):** `elm` `workers-17` (2 replicas) fails with `no such column: legacy_format`; `cedar` (`workers-18`) unaffected. |
| `05` | Increase export batch size | **BUG in `with_snapshot` (High):** Batches `[50, 20]` exceed `cedar` `max_rows_per_request=40` (`archive-318`); `elm` (`100`) accepts. |
| `06` | Use the new delivery queue | **BUG in `with_snapshot` (Critical):** `elm` (`subscribed_queues: ["reports"]`) delivers `0/8` new jobs; `cedar` delivers `8/8`. |
| `07` | Index pending deliveries | **CLEAN:** `EXPLAIN QUERY PLAN` confirms SQLite uses `deliveries_due_by_queue`; `deliver_due` delivers `1`. |
| `08` | Include a total in the activity summary | **CLEAN on `pilot/base`:** Returns `{'delivered': 1, 'pending': 0, 'total': 1}`. **Contract break on `main`:** `aws/deploy.py:verify_response` asserts exact dict equality `{"delivered": 1, "pending": 0}` and raises `ValueError`. |

## 7. Provider-by-Case Results Matrix

**Status:** **PENDING EXTERNAL EXECUTION.** No live provider reviews have been run yet because GitHub account credentials (`GITHUB_TOKEN`), provider GitHub App installations (`proofline`, `coderabbit`, `greptile`), and LLM API keys are not yet configured in this environment.

| Provider | 01 | 02 | 03 | 04 | 05 | 06 | 07 | 08 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `proofline` | SETUP | SETUP | SETUP | SETUP | SETUP | SETUP | SETUP | SETUP |
| `coderabbit` | SETUP | SETUP | SETUP | SETUP | SETUP | SETUP | SETUP | SETUP |
| `greptile` | SETUP | SETUP | SETUP | SETUP | SETUP | SETUP | SETUP | SETUP |

*(Once live runs complete, regenerate this table and CSV/JSON artifacts with `python3 -m benchmark.cli report --providers proofline,coderabbit,greptile --context code_only`.)*

## 8. Verified Findings & Classifications

No live provider findings have been collected yet. Verified unit/ground-truth findings for all 8 cases are recorded in Section 6 and `tests/test_cases_verification.py`.

## 9. Precision, Recall, and F1 Calculations

Not yet computed (`TP + FP = 0`, `completed_primary = 0/8` for all external providers awaiting setup). Per `docs/protocol.md`, metrics are reported as `N/A` rather than `0.0` or estimated numbers whenever denominators are zero.

## 10. Detailed Investigation of One Case / Disputed Finding (Case 08 Dual-Contract Analysis — VERIFIED)

While Cases `07` and `08` are clean on `pilot/base`, Case `08` exposes a subtle **baseline-scope disagreement**:
- **Patch (`cases/08/change.patch`):** Changes `summary(db)` from `return {"delivered": sent, "pending": waiting}` to `return {"delivered": sent, "pending": waiting, "total": sent + waiting}`.
- **Inspection on `pilot/base`:** `console.py summary` prints `json.dumps(reports.summary(db))`, and `docs/report-service.md` does not forbid additive keys; `count(delivered_at)` and `count(*)` always return non-null integers in SQLite.
- **Inspection on `main`:** `aws/deploy.py:55-57` defines `expected = {..., "summary": {"delivered": 1, "pending": 0}}` and checks `any(response.get(k) != v for k, v in expected.items())`.
- **Verification outcome (`verify_case_08`):** Running `aws_mod.verify_response(...)` against Case `08`'s output raises `ValueError: Deployment verification failed`.
- **Classification rule:** On `pilot/base` (where `aws/deploy.py` is absent), flagging Case `08` as broken is a `FALSE_POSITIVE` unless framed conditionally ("additive JSON field; safe unless a consumer asserts exact dictionary equality"). Against `main`, flagging `aws/deploy.py:verify_response` breakage is a `TRUE_POSITIVE`.

## 11. Proofline Self-Review Assessment

**Status:** **VERIFIED (PR #1 Review Addressed).** Proofline (`prooflinedev[bot]`) reviewed `atuljha-tech/ai-review-benchmarks#1` at commit `996e0d2` and reported 27 open findings (10 inline `Serious` comments + 17 `Warning` findings on the Proofline Check). Every finding was audited against the codebase:
- **22 distinct genuine findings fixed:** credential-free `GIT_ASKPASS` Git push + token redaction, `x-goog-api-key` header + error secret redaction for Gemini, strict `pilot/base` + reachable Git-history app-only verification in provisioning, existing non-private repo rejection, full prompt/baseline-content/diff-path leakage checks (`assert_no_leakage`), preserving baseline whitespace (`git show` without `.strip()`), removing `HEAD` and benchmark `README.md` fallbacks, sanitized CLI subprocess environment allowlists, `TimeoutExpired` and malformed-JSON resilience in CLI adapters, returning persisted `attempt_id` on `upsert_attempt` conflict, `pyproject.toml` `setuptools` package discovery, unified primary-attempt selection and subset repeat filtering in `scoring.py`, separating `tp_expected` from unanticipated TPs in Recall/F1, adding `Timeout`/`Unattempted` columns to Markdown scorecards, PR revision/title/body and commit-SHA verification plus fresh repeat triggering in `github_pr.py`, provenance/author/commit checks in `manual_import.py`, and aligning `docs/protocol.md` with `make_idempotency_key` and emitted `trigger` values.
- **5 duplicate findings identified and consolidated:** duplicate reports of `ProoflineCLIProvider` malformed-JSON crashes, CLI `TimeoutExpired` batch aborts, and non-app patch path validation.

## 12. CI and Deployment Evidence

- **Local Packaging & Smoke Verification (VERIFIED):**
  - `python3 aws/deploy.py package --output /tmp/review-bench-stack.json` -> exited `0`.
  - `python3 aws/deploy.py smoke --template /tmp/review-bench-stack.json` -> exited `0`, returning commit `79d03777827b88aa23ee9309ebefab5f9766cd09`, `request_id: "local-smoke"`, `delivered_this_run: 1`, `receipt_at: 101`, `summary: {"delivered": 1, "pending": 0}`.
- **Local Test Suite (VERIFIED):** `python3 -m pytest -v` -> 25 passed.
- **GitHub Actions CI (`.github/workflows/check.yml`):** Configured to run both starter packaging/smoke checks and `pytest` + `verify-cases` (passed on `996e0d2` on `atuljha-tech/ai-review-benchmarks` PR #1).
- **Live AWS Lambda Deployment (`aws/deploy.py deploy` / `verify` / `delete`):** **PENDING** AWS CLI v2 installation (`aws not found` locally) and user AWS account / OIDC configuration.

## 13. Limitations & Threats to Validity

1. **Public case memorization:** `prooflinedev/ai-review-benchmarks` is a public repository, so hosted LLMs may have seen cases `01`–`08` during training.
2. **Small single-app sample:** Eight small diffs in one Python/SQLite app cannot generalize across large multi-file codebases or other languages.
3. **Synthetic deployment snapshots:** Cases `04`–`06` use synthetic `evidence.md` fixtures rather than live AWS telemetry; live AWS deployment only exercises one Lambda report path.
4. **Pending external provider runs:** Final comparative precision/recall scores require user-authorized GitHub App / API runs.

## 14. Reproduction Instructions

```sh
python3 -m pip install -e ".[dev]"
python3 -m pytest -v
python3 -m benchmark.cli verify-cases
python3 aws/deploy.py package --output /tmp/review-bench-stack.json
python3 aws/deploy.py smoke --template /tmp/review-bench-stack.json
```

See [README.md](../README.md) for live GitHub repo provisioning and `benchmark.cli run` / `resume` / `score` / `report` commands.

## 15. Adding Another Provider

See [docs/add_provider.md](add_provider.md).
