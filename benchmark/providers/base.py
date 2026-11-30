"""Abstract provider contract, retry policy, and shared review-parsing helpers."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
import hashlib
import time
from typing import Callable, TypeVar

from benchmark.models import (
    AttemptStatus,
    ContextMode,
    ExtractedFinding,
    IsolatedReviewInput,
    ReviewAttempt,
    RunKind,
    make_idempotency_key,
    utc_now_iso,
)

T = TypeVar("T")


class TransientProviderError(RuntimeError):
    """Retryable network/5xx/rate-limit error."""


class QuotaExceededError(RuntimeError):
    """Non-retryable provider credit, plan, or quota exhaustion."""

    def __init__(self, message: str, quota_info: dict | None = None) -> None:
        super().__init__(message)
        self.quota_info = quota_info or {}


@dataclass(frozen=True)
class RetryPolicy:
    max_retries: int = 2
    base_delay_seconds: float = 2.0
    max_delay_seconds: float = 20.0


@dataclass(frozen=True)
class ProviderReadiness:
    provider: str
    ready: bool
    integration_type: str
    summary: str
    setup_steps: list[str] = field(default_factory=list)
    detected_model_or_plan: str = "unknown"


@dataclass(frozen=True)
class AttemptContext:
    run_id: str
    run_kind: RunKind = RunKind.PRIMARY
    repeat_index: int = 0
    timeout_seconds: int = 600
    poll_interval_seconds: int = 15
    retry_policy: RetryPolicy = field(default_factory=RetryPolicy)


def run_with_retries(
    fn: Callable[[], T],
    policy: RetryPolicy,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[T, int]:
    """Execute fn with bounded exponential backoff on TransientProviderError."""
    retries = 0
    while True:
        try:
            return fn(), retries
        except TransientProviderError:
            if retries >= policy.max_retries:
                raise
            delay = min(policy.base_delay_seconds * (2 ** retries), policy.max_delay_seconds)
            sleep_fn(delay)
            retries += 1


def build_base_attempt(
    provider: str,
    review_input: IsolatedReviewInput,
    ctx: AttemptContext,
    trigger: str,
    pr_ref: str,
    model_or_plan: str,
) -> ReviewAttempt:
    idem = make_idempotency_key(
        provider=provider,
        case_id=review_input.case_id,
        base_sha=review_input.base_sha,
        head_sha=review_input.head_sha,
        context_mode=review_input.context_mode,
        run_kind=ctx.run_kind,
        repeat_index=ctx.repeat_index,
    )
    attempt_id = hashlib.sha256(f"{ctx.run_id}:{idem}".encode("utf-8")).hexdigest()[:16]
    return ReviewAttempt(
        attempt_id=attempt_id,
        idempotency_key=idem,
        run_id=ctx.run_id,
        provider=provider,
        case_id=review_input.case_id,
        context_mode=review_input.context_mode,
        base_sha=review_input.base_sha,
        head_sha=review_input.head_sha,
        pr_ref=pr_ref,
        trigger=trigger,
        provider_model_or_plan=model_or_plan,
        run_kind=ctx.run_kind,
        repeat_index=ctx.repeat_index,
        retry_count=0,
        started_at=utc_now_iso(),
        completed_at=None,
        status=AttemptStatus.UNATTEMPTED,
    )


def format_isolated_review_prompt(review_input: IsolatedReviewInput) -> str:
    """Render an identical, answer-key-free review prompt for CLI or API reviewers."""
    sections = [
        "You are reviewing a pull request on an internal Python/SQLite scheduled-report service.",
        "Focus on correctness bugs, data loss, edge cases, schema/migration risks, and deployment mismatches.",
        "If deployment/runtime configuration is required to verify safety and is not provided, state that explicitly.",
        "",
        f"## Pull Request Title\n{review_input.title}",
        "",
        f"## Pull Request Description\n{review_input.body}",
        "",
        f"## Base Commit: {review_input.base_sha}",
        f"## Head Commit: {review_input.head_sha}",
        "",
        "## Unified Diff",
        "```diff",
        review_input.diff.rstrip(),
        "```",
    ]
    if review_input.base_files:
        sections.extend(["", "## Repository Baseline Files"])
        for rel_path, content in sorted(review_input.base_files.items()):
            sections.extend([f"### {rel_path}", "```", content.rstrip(), "```"])
    sections.extend(
        [
            "",
            "## Response Format",
            "Return JSON with keys: `verdict` ('approve' | 'comment' | 'request_changes') and "
            "`findings` (list of `{file_path, line, severity, summary, details}`). "
            "If the change is safe and you found no defects, return an empty `findings` list.",
        ]
    )
    return "\n".join(sections)


class ReviewerProvider(ABC):
    """Common interface implemented by all benchmark reviewer integrations."""

    name: str
    integration_type: str

    @abstractmethod
    def check_readiness(self) -> ProviderReadiness:
        """Inspect local tooling/credentials/config without modifying repository state."""

    @abstractmethod
    def run_review(self, review_input: IsolatedReviewInput, ctx: AttemptContext) -> ReviewAttempt:
        """Execute or collect one review for the given isolated input."""
