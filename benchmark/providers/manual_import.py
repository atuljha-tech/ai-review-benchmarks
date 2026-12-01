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
from benchmark.providers.base import normalize_line_number
from benchmark.providers.github_pr import (
    GITHUB_APP_SPECS,
    extract_findings_from_github_payload,
    filter_github_items,
    has_completed_terminal_review,
)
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
    if not isinstance(raw, dict):
        raise ValueError("Exported review JSON must be an object.")

    if raw.get("repo") and raw.get("pr_number") is not None:
        exported_pr_ref = f"{raw['repo']}#{raw['pr_number']}"
        if exported_pr_ref != pr_ref:
            raise ValueError(
                f"Exported PR '{exported_pr_ref}' does not match requested pr_ref '{pr_ref}'."
            )
    pr_meta = raw.get("pr") if isinstance(raw.get("pr"), dict) else {}
    if pr_meta.get("number") is not None and not pr_ref.endswith(f"#{pr_meta['number']}"):
        raise ValueError(
            f"Exported PR #{pr_meta['number']} does not match requested pr_ref '{pr_ref}'."
        )

    exported_base = raw.get("base_sha") or (pr_meta.get("base") or {}).get("sha")
    exported_head = raw.get("head_sha") or (pr_meta.get("head") or {}).get("sha")
    if case.base_sha and exported_base and exported_base != case.base_sha:
        raise ValueError(
            f"Exported base_sha '{exported_base}' does not match case {case_id} pinned '{case.base_sha}'."
        )
    if case.head_sha and exported_head and exported_head != case.head_sha:
        raise ValueError(
            f"Exported head_sha '{exported_head}' does not match case {case_id} pinned '{case.head_sha}'."
        )

    base_sha = exported_base or case.base_sha or "pilot/base"
    head_sha = exported_head or case.head_sha or f"case-{case_id}"
    pinned_head = case.head_sha or (head_sha if head_sha != f"case-{case_id}" else None)

    allowed_logins: set[str] | None = None
    if provider in GITHUB_APP_SPECS:
        allowed_logins = {b.lower() for b in GITHUB_APP_SPECS[provider].bot_logins}
    elif isinstance(raw.get("bot_logins"), list):
        allowed_logins = {str(b).lower() for b in raw["bot_logins"]}

    raw_reviews = raw.get("reviews", [])
    raw_rc = raw.get("review_comments", [])
    raw_ic = raw.get("issue_comments", [])

    reviews = filter_github_items(
        raw_reviews,
        allowed_logins=allowed_logins,
        pinned_head_sha=pinned_head,
        require_commit_match=bool(pinned_head),
    )
    review_comments = filter_github_items(
        raw_rc,
        allowed_logins=allowed_logins,
        pinned_head_sha=pinned_head,
        require_commit_match=bool(pinned_head),
    )
    issue_comments = filter_github_items(
        raw_ic,
        allowed_logins=allowed_logins,
    )

    findings = extract_findings_from_github_payload(reviews, review_comments, issue_comments)

    if not findings and raw.get("findings") and allowed_logins is None:
        findings = [
            ExtractedFinding(
                finding_id=f"imp-{i}",
                file_path=item.get("file_path"),
                line=normalize_line_number(item.get("line")),
                severity=str(item.get("severity", "comment")),
                summary=str(item.get("summary", ""))[:180],
                raw_text=str(item.get("raw_text", item.get("summary", ""))),
                comment_url=item.get("comment_url"),
            )
            for i, item in enumerate(raw["findings"], start=1)
        ]

    if not has_completed_terminal_review(reviews) and not findings:
        raise ValueError(
            f"Export '{payload_path}' contains no attributable reviews or findings for provider '{provider}' on case {case_id}."
        )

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
