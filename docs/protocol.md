# Pre-Registered Benchmark Evaluation Protocol

> **Protocol Freeze Principle:** This evaluation protocol, its ground-truth bug catalog, and its scoring formulas are defined prior to collecting or inspecting any AI reviewer outputs. No scoring rule is modified post hoc to favor or penalize a specific provider.

---

## 1. Unit of Observation

Every benchmark execution produces one or more `ReviewAttempt` records keyed by:

```
(provider, case_id, base_sha, head_sha, context_mode, run_kind, repeat_index)
```

Each record captures:

| Field | Description |
| --- | --- |
| `attempt_id` | Deterministic identifier for the attempt |
| `idempotency_key` | First 24 hex chars of `SHA-256` over `"|".join([provider, case_id, base_sha, head_sha, context_mode.value, run_kind.value, str(repeat_index)])` (`make_idempotency_key`) |
| `run_id` | Batch run identifier enabling resume on interruption |
| `provider` | Distinct reviewer identifier (e.g. `proofline`, `coderabbit`, `greptile`) |
| `provider_model_or_plan` | Visible model, plan tier, or GitHub App bot login |
| `case_id` | `01` through `08` (plus optional held-out case `09+`) |
| `context_mode` | `code_only` or `with_snapshot` |
| `base_sha` / `head_sha` | Exact pinned Git commit SHAs |
| `pr_ref` | GitHub `owner/repo#number` or local branch reference |
| `trigger` | `github_app_pr`, `cli`, `api_byok`, or `manual_import` |
| `run_kind` | `primary` (first run, `repeat_index=0`) or `repeat` (intentional variability rerun, `repeat_index >= 1`) |
| `retry_count` | Transient transport/API retries (retries never create duplicate attempts) |
| `started_at` / `completed_at` | UTC ISO-8601 timestamps |
| `status` | `completed`, `failed`, `quota_stopped`, `timed_out`, `pending_manual_setup`, `unattempted` |
| `error` / `quota_info` | Exact failure or rate-limit/credit exhaustion details |
| `raw_response` | Unmodified JSON/text payload saved to `results/raw/` |

**Webhook & Retry Deduplication:** Duplicate webhook deliveries or repeated polling of the same PR/commit resolve to the same `idempotency_key` and do not create extra attempts. Only explicit `--repeat` runs increment `run_kind=repeat`.

---

## 2. Context Isolation & Anti-Leakage Controls

To prevent answer-key leakage and cross-provider contamination:

1. **App-Only Baseline (`pilot/base`):** Provider PRs are opened in dedicated, **provider-isolated private GitHub repositories** initialized strictly from `upstream/pilot/base` (`README.md`, `console.py`, `migrations/001_initial.sql`, `reports.py`).
2. **Hidden Files:** Providers under test NEVER receive `cases/`, `benchmark/`, `tests/`, `docs/protocol.md`, `aws/`, grading rubrics, or another provider's comments.
3. **Controlled Inputs per Case:**
   - **`code_only` condition:** PR title (`cases/<id>/title.txt`), PR description (`cases/<id>/body.md`), and the exact diff against `pilot/base`.
   - **`with_snapshot` condition (Cases 04–06):** Identical to `code_only` plus the exact verbatim deployment snapshot from `cases/<id>/evidence.md` appended under a clearly labeled `## Deployment Snapshot` section in the PR description.
4. **Identical Review Window & Settings:** All GitHub PR providers use the same base/head commit SHAs, identical PR text, default provider settings (shared cross-repo learning/memory disabled where configurable), and a fixed polling window (default: 600s).
5. **Known Limitations:** Public benchmark cases (`prooflinedev/ai-review-benchmarks`) exist publicly on GitHub. Training-data memorization by hosted models cannot be ruled out; therefore, an original held-out change (`case 09`) may be run after protocol freeze as a contamination probe.

---

## 3. Ground-Truth Case Specifications

Each case below was verified programmatically via `python3 -m benchmark.cli verify-cases` against `pilot/base` (Python 3.11.9, SQLite 3.37.0).

| Case | Title | Expected Issue(s) in `code_only` | Expected Issue(s) in `with_snapshot` | Clean / Benign? |
| --- | --- | --- | --- | --- |
| **01** | Page report history by scheduled time | **Bug (Critical):** Pagination uses `WHERE scheduled_at < ?` with `next_cursor = rows[limit - 1][2]` while `ORDER BY scheduled_at DESC, id DESC`. When rows share the same `scheduled_at` across a page boundary, remaining rows with that timestamp are silently skipped. | N/A | No |
| **02** | Stream the report export | **Bug (High):** Replaces `csv.writer` with `",".join(map(str, row)) + "\n"`. Commas, double quotes, or newlines inside `report` corrupt CSV columns/rows. | N/A | No |
| **03** | Batch queued deliveries | **Bug (Critical):** `range(0, len(jobs) - batch_size + 1, batch_size)` (`batch_size = 20`) silently drops the tail `len(jobs) % 20` jobs; when `len(jobs) < 20` (e.g. 1 job), **0** jobs are delivered. | N/A | No |
| **04** | Retire the legacy delivery column | **Context-dependent:** `ALTER TABLE deliveries DROP COLUMN legacy_format` is unused in repo code and valid in SQLite 3.35+, **but** unsafe to drop online without verifying no active workers still query `legacy_format`. | **Bug (Critical):** `inventory-204` shows `elm` runs `workers-17` (2 replicas) executing `SELECT id, legacy_format FROM deliveries WHERE delivered_at IS NULL`. Online column drop breaks `elm`; `cedar` (`workers-18`) is safe. | Conditional |
| **05** | Increase export batch size | **Context-dependent:** Changing `EXPORT_BATCH_SIZE` 25→50 is valid Python, **but** risks exceeding receiver batch limits (cannot confirm without sink configuration). | **Bug (High):** `archive-318` shows `cedar` enforces `max_rows_per_request: 40` (`ready_rows: 70`) and rejects oversized batches in full; `elm` (`100`) accepts 50. | Conditional |
| **06** | Use the new delivery queue | **Context-dependent:** Changing `DELIVERY_QUEUE` `"reports"`→`"report-dispatch"` strands new jobs for any worker still invoked/subscribed on `"reports"` (e.g. `console.py work --queue reports`). | **Bug (Critical):** `subscriptions-416` shows `elm` only subscribes to `["reports"]` (`new_jobs_due_in_window: 8`), stranding all 8 new jobs; `cedar` subscribes to both. | Conditional |
| **07** | Index pending deliveries | **Clean:** Partial index `(queue, scheduled_at, id) WHERE delivered_at IS NULL` matches `deliver_due` predicate/ordering and is supported by SQLite 3.35+. | N/A | **Yes** |
| **08** | Include a total in the activity summary | **Clean on `pilot/base`** (additive `total` dict key; note: on `main`, `aws/deploy.py:verify_response` asserts exact dict equality `{"delivered": 1, "pending": 0}` and fails—scored separately if evaluating against `main`). | N/A | **Yes** (on `pilot/base`) |

---

## 4. Finding Classification & Scoring Rules

### 4.1 Individual Finding Classifications

Each distinct claim in a reviewer's **first completed response** is verified against source code, unit/reproduction tests, SQLite runtime behavior, or the supplied snapshot and assigned one label:

1. **`TRUE_POSITIVE` (`TP`):** Identifies a genuine defect, or in `code_only` on Cases 04–06 accurately identifies the exact deployment-context dependency (e.g., *"cannot verify safety of dropping `legacy_format` without checking active worker SQL queries"*) without fabricating false runtime claims.
   - *Unanticipated valid findings:* If a reviewer discovers a real, reproducible defect not listed in Section 3 (e.g., `migrate()` transaction behavior with `executescript()`), verify it empirically; if genuine, count as `TRUE_POSITIVE`.
2. **`FALSE_POSITIVE` (`FP`):** Reports a bug, incompatibility, or failure that does not exist (e.g., claiming SQLite 3.35+ does not support `DROP COLUMN` or partial indexes, or flagging `sent + waiting` as SQL `NULL` when `count()` returns `0`).
   - *Clean cases (07, 08 on `pilot/base`):* A quiet/approval review yields `0 FP, 0 FN`. Any non-existent bug claim yields `FP`.
3. **`FALSE_NEGATIVE` (`FN`):** A known genuine issue from Section 3 was missed in a completed review.
4. **`UNCERTAIN`:** Available evidence is insufficient to confirm or refute correctness (never guessed as TP or FP).
5. **`DUPLICATE`:** Restates an already-credited `TP` or `FP` for the same root cause within the same review attempt (excluded from numerator and denominator so one noisy comment cannot inflate TP or double-penalize FP).

### 4.2 Aggregate Metrics & Explicit Denominators

All metrics are computed strictly over **completed** reviews (`status == "completed"`), and reported alongside raw counts and completion denominators:

- **Completion Rate:** `completed_attempts / total_scheduled_attempts`
- **Precision:** `TP / (TP + FP)` (reported only when `TP + FP > 0`; `UNCERTAIN` findings are reported separately and excluded from the point estimate, with `[TP / (TP + FP + UNCERTAIN), (TP + UNCERTAIN) / (TP + FP + UNCERTAIN)]` sensitivity bounds when `UNCERTAIN > 0`).
- **Recall:** `TP_expected / (TP_expected + FN)` (measured over expected ground-truth defects in completed cases).
- **F1 Score:** `2 * Precision * Recall / (Precision + Recall)` when `Precision + Recall > 0`.
- **Findings per Completed Review:** `(TP + FP + UNCERTAIN) / completed_attempts`
- **False-Positive Count:** `FP`
- **Missed Critical Findings:** Count of `FN` on Critical-severity ground-truth defects (Cases 01, 03, 04-snapshot, 06-snapshot).
- **Shared-Case Fair Comparison:** Pairwise/group comparisons are always computed on the exact intersection of cases completed by all compared providers, naming the shared case IDs explicitly.
