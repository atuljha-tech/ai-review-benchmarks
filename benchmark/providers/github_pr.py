"""GitHub Pull Request reviewer adapter for GitHub App integrations (Proofline, CodeRabbit, Greptile, etc.)."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
import time
from typing import Any, Callable
import httpx

from benchmark.cases import assert_no_leakage
from benchmark.models import (
    AttemptStatus,
    ExtractedFinding,
    IsolatedReviewInput,
    ReviewAttempt,
    RunKind,
    utc_now_iso,
)
from benchmark.providers.base import (
    AttemptContext,
    ProviderReadiness,
    QuotaExceededError,
    ReviewerProvider,
    TransientProviderError,
    build_base_attempt,
    normalize_line_number,
    redact_secrets,
    run_with_retries,
)

QUOTA_PHRASES = (
    "quota exceeded",
    "rate limit exceeded",
    "out of credits",
    "insufficient credits",
    "no remaining credits",
    "free trial has expired",
    "trial expired",
    "upgrade your plan",
    "billing required",
    "monthly limit reached",
)

NON_ACTIONABLE_STATUS_PHRASES = (
    "review in progress",
    "currently reviewing",
    "generating review",
    "walkthrough in progress",
)

TERMINAL_REVIEW_STATES = {"APPROVED", "CHANGES_REQUESTED", "COMMENTED"}


@dataclass(frozen=True)
class GitHubAppSpec:
    provider_name: str
    repo_env_var: str
    bot_logins: tuple[str, ...]
    display_name: str
    trigger_comment: str | None = None
    setup_docs_url: str = ""
    default_repo: str | None = None
    extra_setup_notes: list[str] = field(default_factory=list)


GITHUB_APP_SPECS: dict[str, GitHubAppSpec] = {
    "proofline": GitHubAppSpec(
        provider_name="proofline",
        repo_env_var="PROOFLINE_BENCH_REPO",
        bot_logins=("proofline[bot]", "proofline-ai[bot]", "prooflinedev[bot]", "proofline"),
        display_name="Proofline GitHub App",
        setup_docs_url="https://proofline.sh/pricing/",
        extra_setup_notes=[
            "Install the Proofline GitHub App on your isolated private repo (e.g. <user>/bench-proofline).",
            "Export GITHUB_TOKEN (with repo read/write PR scope) and PROOFLINE_BENCH_REPO=<owner>/<repo>.",
        ],
    ),
    "coderabbit": GitHubAppSpec(
        provider_name="coderabbit",
        repo_env_var="CODERABBIT_BENCH_REPO",
        bot_logins=("coderabbitai[bot]", "coderabbit[bot]", "coderabbitai"),
        display_name="CodeRabbit GitHub App",
        trigger_comment="@coderabbitai full review",
        setup_docs_url="https://www.coderabbit.ai/pricing",
        extra_setup_notes=[
            "Install the CodeRabbit GitHub App on <user>/bench-coderabbit (14-day trial covers private PRs).",
            "Export GITHUB_TOKEN and CODERABBIT_BENCH_REPO=<owner>/<repo>.",
        ],
    ),
    "greptile": GitHubAppSpec(
        provider_name="greptile",
        repo_env_var="GREPTILE_BENCH_REPO",
        bot_logins=("greptile-apps[bot]", "greptile[bot]", "greptile-ai[bot]"),
        display_name="Greptile GitHub App",
        trigger_comment="@greptileai review",
        setup_docs_url="https://www.greptile.com/pricing",
        extra_setup_notes=[
            "Install the Greptile GitHub App on <user>/bench-greptile (Free Starter gives 50 credits/month).",
            "Export GITHUB_TOKEN and GREPTILE_BENCH_REPO=<owner>/<repo>.",
        ],
    ),
}


def _looks_like_quota_message(text: str) -> bool:
    low = text.lower()
    return any(p in low for p in QUOTA_PHRASES)


def _looks_in_progress(text: str) -> bool:
    low = text.lower()
    return any(p in low for p in NON_ACTIONABLE_STATUS_PHRASES)


def filter_github_items(
    items: list[dict[str, Any]],
    allowed_logins: set[str] | None = None,
    pinned_head_sha: str | None = None,
    require_commit_match: bool = False,
    excluded_ids: set[Any] | None = None,
) -> list[dict[str, Any]]:
    """Filter GitHub reviews or comments by author login, commit SHA, and seen IDs."""
    out: list[dict[str, Any]] = []
    for item in items:
        if excluded_ids and item.get("id") in excluded_ids:
            continue
        if allowed_logins is not None:
            login = ((item.get("user") or {}).get("login") or "").lower()
            if login not in allowed_logins:
                continue
        if require_commit_match and pinned_head_sha:
            commit_id = item.get("commit_id") or item.get("original_commit_id")
            if commit_id != pinned_head_sha:
                continue
        out.append(item)
    return out


def has_completed_terminal_review(reviews: list[dict[str, Any]]) -> bool:
    """Return True if any review has a terminal state and is not an in-progress placeholder."""
    return any(
        (r.get("state") in TERMINAL_REVIEW_STATES)
        and not _looks_in_progress(r.get("body") or "")
        for r in reviews
    )


def extract_findings_from_github_payload(
    reviews: list[dict[str, Any]],
    review_comments: list[dict[str, Any]],
    issue_comments: list[dict[str, Any]],
) -> list[ExtractedFinding]:
    """Extract normalized findings from PR reviews, inline diff comments, and issue comments."""
    findings: list[ExtractedFinding] = []
    idx = 0

    for c in review_comments:
        body = (c.get("body") or "").strip()
        if not body or _looks_in_progress(body):
            continue
        idx += 1
        findings.append(
            ExtractedFinding(
                finding_id=f"gh-rc-{c.get('id', idx)}",
                file_path=c.get("path"),
                line=normalize_line_number(c.get("line")) or normalize_line_number(c.get("original_line")),
                severity="inline_comment",
                summary=body.splitlines()[0][:180],
                raw_text=body,
                comment_url=c.get("html_url"),
            )
        )

    for r in reviews:
        body = (r.get("body") or "").strip()
        if not body or _looks_in_progress(body):
            continue
        idx += 1
        findings.append(
            ExtractedFinding(
                finding_id=f"gh-rev-{r.get('id', idx)}",
                file_path=None,
                line=None,
                severity=str(r.get("state") or "COMMENTED").lower(),
                summary=body.splitlines()[0][:180],
                raw_text=body,
                comment_url=r.get("html_url"),
            )
        )

    for ic in issue_comments:
        body = (ic.get("body") or "").strip()
        if not body or _looks_in_progress(body):
            continue
        idx += 1
        findings.append(
            ExtractedFinding(
                finding_id=f"gh-ic-{ic.get('id', idx)}",
                file_path=None,
                line=None,
                severity="issue_comment",
                summary=body.splitlines()[0][:180],
                raw_text=body,
                comment_url=ic.get("html_url"),
            )
        )

    return findings


def _expected_branch(review_input: IsolatedReviewInput) -> str:
    if review_input.context_mode.value == "with_snapshot":
        return f"pilot/{review_input.case_id}-snapshot"
    return f"pilot/{review_input.case_id}"


def _pinned_sha(sha: str, placeholder: str) -> str | None:
    return sha if sha and sha != placeholder else None


def _verify_pr_matches_input(pr: dict[str, Any], review_input: IsolatedReviewInput) -> None:
    expected_head_branch = _expected_branch(review_input)
    base_info = pr.get("base") or {}
    head_info = pr.get("head") or {}

    if base_info.get("ref") != "pilot/base":
        raise ValueError(
            f"PR #{pr.get('number')} base ref '{base_info.get('ref')}' != 'pilot/base'."
        )
    if head_info.get("ref") != expected_head_branch:
        raise ValueError(
            f"PR #{pr.get('number')} head ref '{head_info.get('ref')}' != '{expected_head_branch}'."
        )

    pinned_base = _pinned_sha(review_input.base_sha, "pilot/base")
    if pinned_base and base_info.get("sha") != pinned_base:
        raise ValueError(
            f"PR #{pr.get('number')} base SHA '{base_info.get('sha')}' != pinned '{pinned_base}'."
        )

    pinned_head = _pinned_sha(review_input.head_sha, f"case-{review_input.case_id}")
    if pinned_head and head_info.get("sha") != pinned_head:
        raise ValueError(
            f"PR #{pr.get('number')} head SHA '{head_info.get('sha')}' != pinned '{pinned_head}'."
        )

    if (pr.get("title") or "").strip() != review_input.title.strip():
        raise ValueError(f"PR #{pr.get('number')} title does not match isolated case input.")
    if (pr.get("body") or "").strip() != review_input.body.strip():
        raise ValueError(f"PR #{pr.get('number')} body does not match isolated case input.")


class GitHubPRReviewerProvider(ReviewerProvider):
    """Executes real PR reviews via GitHub REST API on an isolated repository."""

    integration_type = "github_app_pr"

    def __init__(
        self,
        spec: GitHubAppSpec,
        token: str | None = None,
        repo_slug: str | None = None,
        api_base: str = "https://api.github.com",
        client: httpx.Client | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.spec = spec
        self.name = spec.provider_name
        self._token = token if token is not None else os.environ.get("GITHUB_TOKEN", "")
        self._repo_slug = repo_slug if repo_slug is not None else (
            os.environ.get(spec.repo_env_var) or spec.default_repo or ""
        )
        self.api_base = api_base.rstrip("/")
        self._client = client
        self._sleep = sleep_fn
        self._monotonic = monotonic_fn

    def _headers(self) -> dict[str, str]:
        return {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self._token}",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def _request(self, client: httpx.Client, method: str, path: str, **kwargs: Any) -> Any:
        url = f"{self.api_base}{path}"
        try:
            resp = client.request(method, url, headers=self._headers(), timeout=30.0, **kwargs)
        except httpx.HTTPError as exc:
            raise TransientProviderError(
                redact_secrets(f"GitHub HTTP transport error: {exc}", [self._token])
            ) from exc
        if resp.status_code in (500, 502, 503, 504):
            raise TransientProviderError(f"GitHub transient {resp.status_code}: {resp.text[:200]}")
        if resp.status_code == 403 and "rate limit" in resp.text.lower():
            raise QuotaExceededError("GitHub API rate limit exceeded", {"status_code": 403})
        if resp.status_code == 429:
            raise TransientProviderError("GitHub API 429 rate limit")
        resp.raise_for_status()
        return resp.json() if resp.content else None

    def check_readiness(self) -> ProviderReadiness:
        missing: list[str] = []
        if not self._token:
            missing.append("Export GITHUB_TOKEN with repo + pull-request scope.")
        if not self._repo_slug:
            missing.append(f"Export {self.spec.repo_env_var}=<owner>/<isolated-private-repo>.")
        if missing:
            return ProviderReadiness(
                provider=self.name,
                ready=False,
                integration_type=self.integration_type,
                summary=f"Missing configuration for {self.spec.display_name}.",
                setup_steps=[*missing, *self.spec.extra_setup_notes],
                detected_model_or_plan=self.spec.display_name,
            )
        return ProviderReadiness(
            provider=self.name,
            ready=True,
            integration_type=self.integration_type,
            summary=f"Configured for isolated repo {self._repo_slug}.",
            setup_steps=[],
            detected_model_or_plan=self.spec.display_name,
        )

    def _find_or_create_pr(
        self,
        client: httpx.Client,
        review_input: IsolatedReviewInput,
    ) -> dict[str, Any]:
        branch = _expected_branch(review_input)
        owner = self._repo_slug.split("/", 1)[0]
        existing = self._request(
            client,
            "GET",
            f"/repos/{self._repo_slug}/pulls",
            params={"state": "open", "head": f"{owner}:{branch}"},
        )
        if existing:
            pr = existing[0]
            _verify_pr_matches_input(pr, review_input)
            return pr
        created = self._request(
            client,
            "POST",
            f"/repos/{self._repo_slug}/pulls",
            json={
                "title": review_input.title,
                "body": review_input.body,
                "head": branch,
                "base": "pilot/base",
            },
        )
        _verify_pr_matches_input(created, review_input)
        return created

    def _allowed_logins(self) -> set[str]:
        return {b.lower() for b in self.spec.bot_logins}

    def _request_paginated(
        self,
        client: httpx.Client,
        path: str,
        retry_policy: Any,
        params: dict[str, Any] | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        items: list[dict[str, Any]] = []
        page = 1
        total_retries = 0
        while True:
            page_params = {**(params or {}), "per_page": 100, "page": page}
            batch, retries = run_with_retries(
                lambda p=page_params: self._request(client, "GET", path, params=p),
                retry_policy,
                sleep_fn=self._sleep,
            )
            total_retries += retries
            if not isinstance(batch, list):
                break
            items.extend(batch)
            if len(batch) < 100:
                break
            page += 1
        return items, total_retries

    def _fetch_pr_bot_activity(
        self,
        client: httpx.Client,
        pr_number: int,
        retry_policy: Any = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], int]:
        from benchmark.providers.base import RetryPolicy

        policy = retry_policy or RetryPolicy(max_retries=0)
        allowed = self._allowed_logins()
        raw_reviews, r1 = self._request_paginated(
            client, f"/repos/{self._repo_slug}/pulls/{pr_number}/reviews", policy
        )
        raw_rc, r2 = self._request_paginated(
            client, f"/repos/{self._repo_slug}/pulls/{pr_number}/comments", policy
        )
        raw_ic, r3 = self._request_paginated(
            client, f"/repos/{self._repo_slug}/issues/{pr_number}/comments", policy
        )
        return (
            filter_github_items(raw_reviews, allowed_logins=allowed),
            filter_github_items(raw_rc, allowed_logins=allowed),
            filter_github_items(raw_ic, allowed_logins=allowed),
            r1 + r2 + r3,
        )

    def _poll_first_response(
        self,
        client: httpx.Client,
        pr_number: int,
        review_input: IsolatedReviewInput,
        ctx: AttemptContext,
    ) -> tuple[dict[str, Any], list[ExtractedFinding], int]:
        deadline = self._monotonic() + ctx.timeout_seconds
        triggered_comment = False
        pinned_head = _pinned_sha(review_input.head_sha, f"case-{review_input.case_id}")
        total_retries = 0

        seen_review_ids: set[Any] = set()
        seen_rc_ids: set[Any] = set()
        seen_ic_ids: set[Any] = set()

        def _post_trigger() -> None:
            self._request(
                client,
                "POST",
                f"/repos/{self._repo_slug}/issues/{pr_number}/comments",
                json={"body": self.spec.trigger_comment},
            )

        if ctx.run_kind == RunKind.REPEAT:
            init_reviews, init_rc, init_ic, retries = self._fetch_pr_bot_activity(
                client, pr_number, ctx.retry_policy
            )
            total_retries += retries
            seen_review_ids = {r.get("id") for r in init_reviews if r.get("id") is not None}
            seen_rc_ids = {c.get("id") for c in init_rc if c.get("id") is not None}
            seen_ic_ids = {ic.get("id") for ic in init_ic if ic.get("id") is not None}
            if self.spec.trigger_comment:
                _, trig_retries = run_with_retries(_post_trigger, ctx.retry_policy, sleep_fn=self._sleep)
                total_retries += trig_retries
                triggered_comment = True

        while True:
            raw_reviews, raw_rc, raw_ic, poll_retries = self._fetch_pr_bot_activity(
                client, pr_number, ctx.retry_policy
            )
            total_retries += poll_retries

            reviews = filter_github_items(
                raw_reviews,
                pinned_head_sha=pinned_head,
                require_commit_match=bool(pinned_head),
                excluded_ids=seen_review_ids,
            )
            review_comments = filter_github_items(
                raw_rc,
                pinned_head_sha=pinned_head,
                require_commit_match=bool(pinned_head),
                excluded_ids=seen_rc_ids,
            )
            issue_comments = filter_github_items(
                raw_ic,
                excluded_ids=seen_ic_ids,
            )

            all_texts = [
                (x.get("body") or "")
                for x in [*reviews, *review_comments, *issue_comments]
            ]
            for text in all_texts:
                if _looks_like_quota_message(text):
                    raise QuotaExceededError(
                        f"{self.spec.display_name} reported quota/trial limit on PR #{pr_number}",
                        {"pr_number": pr_number, "message": text[:300]},
                    )

            findings = extract_findings_from_github_payload(reviews, review_comments, issue_comments)
            if has_completed_terminal_review(reviews) or findings:
                raw_payload = {
                    "pr_number": pr_number,
                    "repo": self._repo_slug,
                    "base_sha": review_input.base_sha,
                    "head_sha": review_input.head_sha,
                    "bot_logins": list(self.spec.bot_logins),
                    "reviews": reviews,
                    "review_comments": review_comments,
                    "issue_comments": issue_comments,
                }
                return raw_payload, findings, total_retries

            if self._monotonic() >= deadline:
                raise TimeoutError(
                    f"Timed out after {ctx.timeout_seconds}s waiting for {self.spec.display_name} on PR #{pr_number}"
                )

            if self.spec.trigger_comment and not triggered_comment and not (reviews or issue_comments):
                _, trig_retries = run_with_retries(_post_trigger, ctx.retry_policy, sleep_fn=self._sleep)
                total_retries += trig_retries
                triggered_comment = True

            self._sleep(ctx.poll_interval_seconds)

    def run_review(self, review_input: IsolatedReviewInput, ctx: AttemptContext) -> ReviewAttempt:
        assert_no_leakage(review_input)
        readiness = self.check_readiness()
        pr_ref = f"{self._repo_slug or 'unconfigured'}#pending"
        attempt = build_base_attempt(
            provider=self.name,
            review_input=review_input,
            ctx=ctx,
            trigger=self.integration_type,
            pr_ref=pr_ref,
            model_or_plan=self.spec.display_name,
        )
        if not readiness.ready:
            attempt.status = AttemptStatus.PENDING_MANUAL_SETUP
            attempt.completed_at = utc_now_iso()
            attempt.error = "; ".join(readiness.setup_steps)
            return attempt

        def _execute_with_client(client: httpx.Client) -> tuple[dict[str, Any], list[ExtractedFinding], str, int]:
            pr, pr_retries = run_with_retries(
                lambda: self._find_or_create_pr(client, review_input),
                ctx.retry_policy,
                sleep_fn=self._sleep,
            )
            raw_payload, findings, poll_retries = self._poll_first_response(
                client, pr["number"], review_input, ctx
            )
            return raw_payload, findings, f"{self._repo_slug}#{pr['number']}", pr_retries + poll_retries

        try:
            if self._client is not None:
                raw_payload, findings, resolved_pr_ref, retries = _execute_with_client(self._client)
            else:
                with httpx.Client() as client:
                    raw_payload, findings, resolved_pr_ref, retries = _execute_with_client(client)
            attempt.retry_count = retries
            attempt.pr_ref = resolved_pr_ref
            attempt.raw_response = raw_payload
            attempt.findings = findings
            attempt.status = AttemptStatus.COMPLETED
            attempt.completed_at = utc_now_iso()
        except QuotaExceededError as exc:
            attempt.status = AttemptStatus.QUOTA_STOPPED
            attempt.error = redact_secrets(str(exc), [self._token])
            attempt.quota_info = exc.quota_info
            attempt.completed_at = utc_now_iso()
        except TimeoutError as exc:
            attempt.status = AttemptStatus.TIMED_OUT
            attempt.error = redact_secrets(str(exc), [self._token])
            attempt.completed_at = utc_now_iso()
        except Exception as exc:
            attempt.status = AttemptStatus.FAILED
            attempt.error = redact_secrets(str(exc), [self._token])
            attempt.completed_at = utc_now_iso()

        return attempt
