"""Abstract provider contract, retry policy, and shared review-parsing helpers."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
import hashlib
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from typing import Any, Callable, Iterable, Mapping, TypeVar

from benchmark.cases import assert_no_leakage, is_allowed_app_path
from benchmark.models import (
    AttemptStatus,
    IsolatedReviewInput,
    ReviewAttempt,
    RunKind,
    make_idempotency_key,
    utc_now_iso,
)

T = TypeVar("T")

SAFE_CLI_BASE_ENV_VARS: tuple[str, ...] = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TERM",
    "TMPDIR",
    "TEMP",
    "TMP",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_CACHE_HOME",
    "XDG_STATE_HOME",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "SYSTEMROOT",
    "USERPROFILE",
    "APPDATA",
    "LOCALAPPDATA",
)

_SECRET_URL_RE = re.compile(r"([?&](?:key|token|access_token|api_key)=)[^&\s'\"]+", re.IGNORECASE)
_AUTH_HEADER_RE = re.compile(r"(Bearer\s+|x-access-token:)[^\s'\"]+", re.IGNORECASE)


def redact_secrets(text: str, secrets: Iterable[str] = ()) -> str:
    """Scrub explicit secret strings and URL/header credential patterns from error text."""
    out = text
    for secret in secrets:
        if secret:
            out = out.replace(secret, "[REDACTED]")
    out = _SECRET_URL_RE.sub(r"\1[REDACTED]", out)
    out = _AUTH_HEADER_RE.sub(r"\1[REDACTED]", out)
    return out


def build_cli_env(
    allowed_vars: tuple[str, ...] = (),
    source_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return a minimal subprocess environment excluding unrelated provider credentials."""
    src = source_env if source_env is not None else os.environ
    env: dict[str, str] = {}
    for key in (*SAFE_CLI_BASE_ENV_VARS, *allowed_vars):
        if key in src:
            env[key] = src[key]
    return env


def normalize_line_number(val: Any) -> int | None:
    """Return int line number, rejecting booleans and non-integer values."""
    if isinstance(val, int) and not isinstance(val, bool):
        return val
    return None


def _decode_stream(val: str | bytes | None) -> str:
    if val is None:
        return ""
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace")
    return val


def _verify_workspace_files_allowed(work: Path) -> None:
    """Ensure every workspace entry outside .git is a regular non-symlink app-allowed file."""
    work_resolved = work.resolve()
    for root, dirs, files in os.walk(work_resolved, followlinks=False):
        if ".git" in dirs:
            dirs.remove(".git")
        root_path = Path(root)
        for d in dirs:
            if (root_path / d).is_symlink():
                raise AssertionError(f"Symlink directory created in reviewer workspace: {d}")
        for fname in files:
            fpath = root_path / fname
            if fpath.is_symlink():
                raise AssertionError(f"Symlink file created in reviewer workspace: {fname}")
            rel = fpath.relative_to(work_resolved).as_posix()
            if not is_allowed_app_path(rel):
                raise AssertionError(f"Non-app file present in reviewer workspace: {rel}")


def run_cli_in_isolated_repo(
    provider_name: str,
    review_input: IsolatedReviewInput,
    ctx: AttemptContext,
    cmd: list[str],
    attempt: ReviewAttempt,
    allowed_env_vars: tuple[str, ...] = (),
    stage_patch: bool = False,
) -> subprocess.CompletedProcess[str] | None:
    """Create a clean temporary Git repo with isolated baseline+patch and run a CLI command.

    Returns CompletedProcess on command exit (0 or non-zero). On timeout or setup failure,
    populates `attempt` with a terminal status (`TIMED_OUT` or `FAILED`) and returns None.
    """
    assert_no_leakage(review_input)
    setup_env = build_cli_env()
    cli_env = build_cli_env(allowed_vars=allowed_env_vars)
    cli_secrets = [cli_env[k] for k in allowed_env_vars if k in cli_env]

    with tempfile.TemporaryDirectory() as td:
        work = Path(td)
        work_resolved = work.resolve()
        for rel, body in review_input.base_files.items():
            dest = (work / rel).resolve()
            if work_resolved not in dest.parents and dest != work_resolved:
                raise AssertionError(f"Path escape in base_files: {rel}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(body, encoding="utf-8")

        try:
            subprocess.run(["git", "init", "-q"], cwd=work, check=True, env=setup_env)
            subprocess.run(["git", "config", "user.email", "bench@example.invalid"], cwd=work, check=True, env=setup_env)
            subprocess.run(["git", "config", "user.name", "Bench"], cwd=work, check=True, env=setup_env)
            subprocess.run(["git", "add", "."], cwd=work, check=True, env=setup_env)
            subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "base"], cwd=work, check=True, env=setup_env)
            if review_input.diff.strip():
                patch_file = work / ".bench.patch"
                patch_file.write_text(review_input.diff, encoding="utf-8")
                subprocess.run(["git", "apply", "-p0", str(patch_file)], cwd=work, check=True, env=setup_env)
                patch_file.unlink()
            if stage_patch:
                subprocess.run(["git", "add", "."], cwd=work, check=True, env=setup_env)
            _verify_workspace_files_allowed(work)

            return subprocess.run(
                cmd,
                cwd=work,
                capture_output=True,
                text=True,
                timeout=ctx.timeout_seconds,
                env=cli_env,
            )
        except subprocess.TimeoutExpired as exc:
            attempt.status = AttemptStatus.TIMED_OUT
            attempt.error = f"{provider_name} timed out after {ctx.timeout_seconds}s"
            attempt.raw_response = {
                "timeout_seconds": ctx.timeout_seconds,
                "stdout": redact_secrets(_decode_stream(exc.stdout), cli_secrets),
                "stderr": redact_secrets(_decode_stream(exc.stderr), cli_secrets),
            }
            attempt.completed_at = utc_now_iso()
            return None
        except (subprocess.SubprocessError, OSError) as exc:
            attempt.status = AttemptStatus.FAILED
            attempt.error = redact_secrets(str(exc), cli_secrets)[:500]
            attempt.completed_at = utc_now_iso()
            return None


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
    assert_no_leakage(review_input)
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
