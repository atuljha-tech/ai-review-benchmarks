"""Tests for GitHub PR provider adapter, LLM API adapter, and manual import."""

import json
from pathlib import Path
import httpx

from benchmark.models import AttemptStatus, ContextMode, IsolatedReviewInput
from benchmark.providers.base import AttemptContext, RetryPolicy
from benchmark.providers.github_pr import GITHUB_APP_SPECS, GitHubPRReviewerProvider
from benchmark.providers.llm_reviewer import LLM_BACKEND_SPECS, LLMAPIReviewerProvider
from benchmark.providers.manual_import import import_github_review_json
from benchmark.storage import BenchmarkStore

ROOT = Path(__file__).resolve().parents[1]


def test_github_pr_provider_polls_review_and_retries_502():
    calls = {"reviews": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/pulls") and request.method == "GET":
            return httpx.Response(200, json=[{"number": 7, "html_url": "https://github.com/u/r/pull/7"}])
        if path.endswith("/pulls/7/reviews"):
            calls["reviews"] += 1
            if calls["reviews"] == 1:
                return httpx.Response(502, text="bad gateway")
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 101,
                        "user": {"login": "proofline[bot]"},
                        "state": "CHANGES_REQUESTED",
                        "body": "Pagination skips tied scheduled_at rows.",
                        "html_url": "https://github.com/u/r/pull/7#pullrequestreview-101",
                    }
                ],
            )
        if path.endswith("/pulls/7/comments"):
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 202,
                        "user": {"login": "proofline[bot]"},
                        "path": "reports.py",
                        "line": 46,
                        "body": "Use composite keyset cursor `(scheduled_at, id)`.",
                        "html_url": "https://github.com/u/r/pull/7#discussion_r202",
                    }
                ],
            )
        if path.endswith("/issues/7/comments"):
            return httpx.Response(
                200,
                json=[{"id": 303, "user": {"login": "human"}, "body": "Ignore human comment"}],
            )
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = GitHubPRReviewerProvider(
        spec=GITHUB_APP_SPECS["proofline"],
        token="tok",
        repo_slug="u/r",
        client=client,
        sleep_fn=lambda _: None,
    )
    inp = IsolatedReviewInput("01", "Title", "Body", "diff", "base", "head", ContextMode.CODE_ONLY)
    attempt = provider.run_review(inp, AttemptContext(run_id="r1", retry_policy=RetryPolicy(max_retries=2)))
    assert attempt.status == AttemptStatus.COMPLETED
    assert attempt.retry_count == 1
    assert attempt.pr_ref == "u/r#7"
    assert len(attempt.findings) == 2
    assert attempt.findings[0].file_path == "reports.py"


def test_github_pr_provider_detects_quota_banner():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/pulls"):
            return httpx.Response(200, json=[{"number": 4}])
        if request.url.path.endswith("/issues/4/comments"):
            return httpx.Response(
                200,
                json=[{"id": 1, "user": {"login": "greptile-apps[bot]"}, "body": "Out of credits. Upgrade your plan."}],
            )
        return httpx.Response(200, json=[])

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = GitHubPRReviewerProvider(
        spec=GITHUB_APP_SPECS["greptile"],
        token="tok",
        repo_slug="u/r",
        client=client,
        sleep_fn=lambda _: None,
    )
    inp = IsolatedReviewInput("04", "Title", "Body", "diff", "base", "head", ContextMode.CODE_ONLY)
    attempt = provider.run_review(inp, AttemptContext(run_id="r1"))
    assert attempt.status == AttemptStatus.QUOTA_STOPPED


def test_llm_api_provider_parses_structured_json():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "verdict": "request_changes",
                                    "findings": [
                                        {
                                            "file_path": "reports.py",
                                            "line": 78,
                                            "severity": "critical",
                                            "summary": "Drops tail jobs when len(jobs) % 20 != 0",
                                            "details": "range(0, len(jobs)-19, 20) skips final jobs",
                                        }
                                    ],
                                }
                            )
                        }
                    }
                ]
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = LLMAPIReviewerProvider(
        spec=LLM_BACKEND_SPECS["groq_reviewer"],
        api_key="test-key",
        client=client,
        sleep_fn=lambda _: None,
    )
    inp = IsolatedReviewInput("03", "Batch", "Body", "diff", "base", "head", ContextMode.CODE_ONLY)
    attempt = provider.run_review(inp, AttemptContext(run_id="r1"))
    assert attempt.status == AttemptStatus.COMPLETED
    assert len(attempt.findings) == 1
    assert attempt.findings[0].severity == "critical"


def test_manual_import_preserves_raw_github_payload(tmp_path: Path):
    payload_file = tmp_path / "pr1.json"
    payload_file.write_text(
        json.dumps(
            {
                "reviews": [
                    {
                        "id": 9,
                        "state": "COMMENTED",
                        "body": "Missed tie-breaker on scheduled_at.",
                        "html_url": "https://github.com/u/r/pull/1#review-9",
                    }
                ],
                "review_comments": [],
                "issue_comments": [],
            }
        ),
        encoding="utf-8",
    )
    store = BenchmarkStore(tmp_path / "bench.sqlite")
    att = import_github_review_json(
        store=store,
        repo_root=ROOT,
        run_id="imp-1",
        provider="proofline",
        case_id="01",
        context_mode=ContextMode.CODE_ONLY,
        payload_path=payload_file,
        pr_ref="u/r#1",
    )
    assert att.status == AttemptStatus.COMPLETED
    assert len(att.findings) == 1
    assert Path(att.raw_response_path).exists()
