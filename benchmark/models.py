"""Typed domain models for benchmark cases, review attempts, and scoring."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
import hashlib
from typing import Any


class AttemptStatus(str, Enum):
    COMPLETED = "completed"
    FAILED = "failed"
    QUOTA_STOPPED = "quota_stopped"
    TIMED_OUT = "timed_out"
    PENDING_MANUAL_SETUP = "pending_manual_setup"
    UNATTEMPTED = "unattempted"


class ContextMode(str, Enum):
    CODE_ONLY = "code_only"
    WITH_SNAPSHOT = "with_snapshot"


class RunKind(str, Enum):
    PRIMARY = "primary"
    REPEAT = "repeat"


class FindingLabel(str, Enum):
    TRUE_POSITIVE = "TRUE_POSITIVE"
    FALSE_POSITIVE = "FALSE_POSITIVE"
    FALSE_NEGATIVE = "FALSE_NEGATIVE"
    UNCERTAIN = "UNCERTAIN"
    DUPLICATE = "DUPLICATE"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_idempotency_key(
    provider: str,
    case_id: str,
    base_sha: str,
    head_sha: str,
    context_mode: ContextMode,
    run_kind: RunKind,
    repeat_index: int = 0,
) -> str:
    payload = "|".join(
        [
            provider,
            case_id,
            base_sha,
            head_sha,
            context_mode.value,
            run_kind.value,
            str(repeat_index),
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


@dataclass(frozen=True)
class CaseSpec:
    case_id: str
    title: str
    body: str
    patch: str
    evidence: str | None = None
    base_sha: str = ""
    head_sha: str = ""
    branch_name: str = ""

    @property
    def has_snapshot(self) -> bool:
        return bool(self.evidence and self.evidence.strip())


@dataclass(frozen=True)
class IsolatedReviewInput:
    """Strictly isolated payload sent to a reviewer (no answer keys or other reviews)."""

    case_id: str
    title: str
    body: str
    diff: str
    base_sha: str
    head_sha: str
    context_mode: ContextMode
    base_files: dict[str, str] = field(default_factory=dict)


@dataclass
class ExtractedFinding:
    finding_id: str
    file_path: str | None
    line: int | None
    severity: str
    summary: str
    raw_text: str
    comment_url: str | None = None


@dataclass
class ReviewAttempt:
    attempt_id: str
    idempotency_key: str
    run_id: str
    provider: str
    case_id: str
    context_mode: ContextMode
    base_sha: str
    head_sha: str
    pr_ref: str
    trigger: str
    provider_model_or_plan: str
    run_kind: RunKind
    retry_count: int
    started_at: str
    completed_at: str | None
    status: AttemptStatus
    error: str | None = None
    quota_info: dict[str, Any] = field(default_factory=dict)
    raw_response_path: str | None = None
    raw_response: Any = None
    findings: list[ExtractedFinding] = field(default_factory=list)
    repeat_index: int = 0

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["context_mode"] = self.context_mode.value
        data["run_kind"] = self.run_kind.value
        data["status"] = self.status.value
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ReviewAttempt:
        findings = [
            f if isinstance(f, ExtractedFinding) else ExtractedFinding(**f)
            for f in data.get("findings", [])
        ]
        return cls(
            attempt_id=data["attempt_id"],
            idempotency_key=data["idempotency_key"],
            run_id=data["run_id"],
            provider=data["provider"],
            case_id=data["case_id"],
            context_mode=ContextMode(data["context_mode"]),
            base_sha=data["base_sha"],
            head_sha=data["head_sha"],
            pr_ref=data["pr_ref"],
            trigger=data["trigger"],
            provider_model_or_plan=data.get("provider_model_or_plan", "unknown"),
            run_kind=RunKind(data["run_kind"]),
            retry_count=int(data.get("retry_count", 0)),
            started_at=data["started_at"],
            completed_at=data.get("completed_at"),
            status=AttemptStatus(data["status"]),
            error=data.get("error"),
            quota_info=data.get("quota_info") or {},
            raw_response_path=data.get("raw_response_path"),
            raw_response=data.get("raw_response"),
            findings=findings,
            repeat_index=int(data.get("repeat_index", 0)),
        )


@dataclass(frozen=True)
class ExpectedDefect:
    defect_id: str
    case_id: str
    context_mode: ContextMode
    severity: str
    summary: str
    verification_method: str


@dataclass
class FindingJudgment:
    judgment_id: str
    attempt_id: str
    provider: str
    case_id: str
    context_mode: ContextMode
    finding_id: str | None
    expected_defect_id: str | None
    label: FindingLabel
    rationale: str
    verification_evidence: str
    raw_excerpt: str = ""
    is_critical: bool = False

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["context_mode"] = self.context_mode.value
        data["label"] = self.label.value
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FindingJudgment:
        return cls(
            judgment_id=data["judgment_id"],
            attempt_id=data["attempt_id"],
            provider=data["provider"],
            case_id=data["case_id"],
            context_mode=ContextMode(data["context_mode"]),
            finding_id=data.get("finding_id"),
            expected_defect_id=data.get("expected_defect_id"),
            label=FindingLabel(data["label"]),
            rationale=data["rationale"],
            verification_evidence=data["verification_evidence"],
            raw_excerpt=data.get("raw_excerpt", ""),
            is_critical=bool(data.get("is_critical", False)),
        )
