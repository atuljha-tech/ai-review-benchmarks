"""Import authentic exported PR review artifacts into the benchmark store."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from benchmark.cases import load_cases
from benchmark.models import (
    AttemptStatus,
    ContextMode,
    ExtractedFinding,
    ReviewAttempt,
    RunKind,
    make_idempotency_key,
    utc_now_iso,
)
from benchmark.providers.github_pr import extract_findings_from_github_payload
from benchmark.storage import BenchmarkStore


def import_github_review_json(
    store: BenchmarkStore,
    repo_root: Path,
    run_id: str,
    provider: str,
    case_id: str,
    context_mode: ContextMode,
    payload_path: Path,
    pr_ref: str,
    model_or_plan: str = "github-app",
    run_kind: RunKind = RunKind.PRIMARY,
    repeat_index: int = 0,
) -> ReviewAttempt:
    """Ingest a raw exported GitHub PR review JSON file with full provenance."""
    cases = {c.case_id: c for c in load_cases(repo_root)}
    if case_id not in cases:
        raise ValueError(f"Unknown case_id: {case_id}")
    case = cases[case_id]
    raw: dict[str, Any] = json.loads(Path(payload_path).read_text(encoding="utf-8"))

    reviews = raw.get("reviews", [])
    review_comments = raw.get("review_comments", [])
    issue_comments = raw.get("issue_comments", [])
    findings = extract_findings_from_github_payload(reviews, review_comments, issue_comments)

    if not findings and raw.get("findings"):
        findings = [
            ExtractedFinding(
                finding_id=f"imp-{i}",
                file_path=item.get("file_path"),
                line=item.get("line"),
                severity=str(item.get("severity", "comment")),
                summary=str(item.get("summary", ""))[:180],
                raw_text=str(item.get("raw_text", item.get("summary", ""))),
                comment_url=item.get("comment_url"),
            )
            for i, item in enumerate(raw["findings"], start=1)
        ]

    base_sha = raw.get("base_sha") or case.base_sha or "pilot/base"
    head_sha = raw.get("head_sha") or case.head_sha or f"case-{case_id}"
    idem = make_idempotency_key(
        provider=provider,
        case_id=case_id,
        base_sha=base_sha,
        head_sha=head_sha,
        context_mode=context_mode,
        run_kind=run_kind,
        repeat_index=repeat_index,
    )
    now = utc_now_iso()
    attempt = ReviewAttempt(
        attempt_id=f"imp-{idem[:12]}",
        idempotency_key=idem,
        run_id=run_id,
        provider=provider,
        case_id=case_id,
        context_mode=context_mode,
        base_sha=base_sha,
        head_sha=head_sha,
        pr_ref=pr_ref,
        trigger="manual_import",
        provider_model_or_plan=model_or_plan,
        run_kind=run_kind,
        repeat_index=repeat_index,
        retry_count=0,
        started_at=now,
        completed_at=now,
        status=AttemptStatus.COMPLETED,
        raw_response=raw,
        findings=findings,
    )
    return store.upsert_attempt(attempt)
