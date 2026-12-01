"""Tests for GitHub PR provider adapter, CLI adapters, LLM API adapter, and manual import."""

import json
import os
from pathlib import Path
import subprocess
import httpx
import pytest

from benchmark.cases import load_cases
from benchmark.models import AttemptStatus, ContextMode, IsolatedReviewInput, RunKind
from benchmark.providers.base import AttemptContext, RetryPolicy
from benchmark.providers.coderabbit_cli import CodeRabbitCLIProvider
from benchmark.providers.github_pr import GITHUB_APP_SPECS, GitHubPRReviewerProvider
from benchmark.providers.llm_reviewer import LLM_BACKEND_SPECS, LLMAPIReviewerProvider
from benchmark.providers.manual_import import import_github_review_json
from benchmark.providers.proofline_cli import ProoflineCLIProvider
from benchmark.storage import BenchmarkStore

ROOT = Path(__file__).resolve().parents[1]


def _pr_payload(
    number: int = 7,
    branch: str = "pilot/01",
    base_sha: str = "base",
    head_sha: str = "head",
    title: str = "Title",
    body: str = "Body",
) -> dict:
    return {
        "number": number,
        "html_url": f"https://github.com/u/r/pull/{number}",
        "title": title,
        "body": body,
        "base": {"ref": "pilot/base", "sha": base_sha},
        "head": {"ref": branch, "sha": head_sha},
    }


def test_github_pr_provider_polls_review_and_retries_502():
    calls = {"reviews": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/pulls") and request.method == "GET":
            return httpx.Response(200, json=[_pr_payload()])
        if path.endswith("/pulls/7/reviews"):
            calls["reviews"] += 1
            if calls["reviews"] == 1:
                return httpx.Response(502, text="bad gateway")
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 101,
                        "commit_id": "head",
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
                        "commit_id": "head",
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
            return httpx.Response(200, json=[_pr_payload(number=4, branch="pilot/04")])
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


def test_github_pr_provider_rejects_mismatched_pr_and_ignores_stale_commits():
    # Case 1: PR head SHA / body mismatch must fail rather than score wrong PR
    def mismatch_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/pulls"):
            return httpx.Response(200, json=[_pr_payload(head_sha="wrong-sha")])
        return httpx.Response(200, json=[])

    prov_mismatch = GitHubPRReviewerProvider(
        spec=GITHUB_APP_SPECS["proofline"],
        token="tok",
        repo_slug="u/r",
        client=httpx.Client(transport=httpx.MockTransport(mismatch_handler)),
        sleep_fn=lambda _: None,
    )
    inp = IsolatedReviewInput("01", "Title", "Body", "diff", "base", "head", ContextMode.CODE_ONLY)
    failed = prov_mismatch.run_review(inp, AttemptContext(run_id="r1"))
    assert failed.status == AttemptStatus.FAILED
    assert "head SHA" in (failed.error or "")

    # Case 2: Stale review on old commit_id is ignored until review on pinned head_sha arrives
    poll = {"n": 0}

    def stale_then_fresh(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/pulls"):
            return httpx.Response(200, json=[_pr_payload()])
        if request.url.path.endswith("/pulls/7/reviews"):
            poll["n"] += 1
            reviews = [
                {
                    "id": 10,
                    "commit_id": "old-commit-sha",
                    "user": {"login": "proofline[bot]"},
                    "state": "COMMENTED",
                    "body": "Stale review from old commit",
                }
            ]
            if poll["n"] >= 2:
                reviews.append(
                    {
                        "id": 11,
                        "commit_id": "head",
                        "user": {"login": "proofline[bot]"},
                        "state": "CHANGES_REQUESTED",
                        "body": "Fresh review for pinned head",
                    }
                )
            return httpx.Response(200, json=reviews)
        return httpx.Response(200, json=[])

    prov_fresh = GitHubPRReviewerProvider(
        spec=GITHUB_APP_SPECS["proofline"],
        token="tok",
        repo_slug="u/r",
        client=httpx.Client(transport=httpx.MockTransport(stale_then_fresh)),
        sleep_fn=lambda _: None,
    )
    att = prov_fresh.run_review(inp, AttemptContext(run_id="r1"))
    assert att.status == AttemptStatus.COMPLETED
    assert len(att.findings) == 1
    assert att.findings[0].raw_text == "Fresh review for pinned head"


def test_github_pr_provider_repeat_triggers_fresh_review_and_ignores_prior():
    state = {"triggered": False, "reviews_calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/pulls"):
            return httpx.Response(200, json=[_pr_payload()])
        if path.endswith("/issues/7/comments") and request.method == "POST":
            state["triggered"] = True
            return httpx.Response(201, json={"id": 999})
        if path.endswith("/pulls/7/reviews"):
            state["reviews_calls"] += 1
            reviews = [
                {
                    "id": 100,
                    "commit_id": "head",
                    "user": {"login": "coderabbitai[bot]"},
                    "state": "COMMENTED",
                    "body": "Old primary review",
                }
            ]
            if state["triggered"]:
                reviews.append(
                    {
                        "id": 101,
                        "commit_id": "head",
                        "user": {"login": "coderabbitai[bot]"},
                        "state": "COMMENTED",
                        "body": "New repeat review",
                    }
                )
            return httpx.Response(200, json=reviews)
        return httpx.Response(200, json=[])

    provider = GitHubPRReviewerProvider(
        spec=GITHUB_APP_SPECS["coderabbit"],
        token="tok",
        repo_slug="u/r",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep_fn=lambda _: None,
    )
    inp = IsolatedReviewInput("01", "Title", "Body", "diff", "base", "head", ContextMode.CODE_ONLY)
    att = provider.run_review(inp, AttemptContext(run_id="r-rep", run_kind=RunKind.REPEAT, repeat_index=1))
    assert state["triggered"] is True
    assert att.status == AttemptStatus.COMPLETED
    assert [f.raw_text for f in att.findings] == ["New repeat review"]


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


def test_gemini_uses_header_and_redacts_api_key_on_error(tmp_path: Path):
    seen_headers: dict[str, str] = {}
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.update(dict(request.headers))
        seen_urls.append(str(request.url))
        return httpx.Response(400, text="Bad request for key=gem-secret-123")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = LLMAPIReviewerProvider(
        spec=LLM_BACKEND_SPECS["gemini_reviewer"],
        api_key="gem-secret-123",
        client=client,
        sleep_fn=lambda _: None,
    )
    inp = IsolatedReviewInput("01", "Title", "Body", "diff", "base", "head", ContextMode.CODE_ONLY)
    attempt = provider.run_review(inp, AttemptContext(run_id="r1"))
    assert seen_headers.get("x-goog-api-key") == "gem-secret-123"
    assert "gem-secret-123" not in seen_urls[0]
    assert attempt.status == AttemptStatus.FAILED
    assert "gem-secret-123" not in (attempt.error or "")

    store = BenchmarkStore(tmp_path / "bench.sqlite")
    saved = store.upsert_attempt(attempt)
    assert "gem-secret-123" not in (saved.error or "")


def test_cli_providers_sanitize_env_and_handle_timeouts(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-unrelated-openai")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp-unrelated-github")
    monkeypatch.setenv("CODERABBIT_API_KEY", "cr-own-key")
    monkeypatch.setenv("PROOFLINE_API_KEY", "pl-own-key")

    captured_envs: list[dict[str, str]] = []
    real_run = subprocess.run

    def fake_run(cmd, *args, **kwargs):
        if cmd and cmd[0] in ("/bin/cr", "/bin/pl"):
            captured_envs.append(dict(kwargs.get("env") or {}))
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=5, output="partial", stderr="timed out")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr("benchmark.providers.base.subprocess.run", fake_run)

    inp = IsolatedReviewInput(
        "01",
        "Title",
        "Body",
        "",
        "base",
        "head",
        ContextMode.CODE_ONLY,
        base_files={"reports.py": "print('ok')\n"},
    )
    ctx = AttemptContext(run_id="r-cli", timeout_seconds=5)

    cr = CodeRabbitCLIProvider(binary="/bin/cr")
    cr_attempt = cr.run_review(inp, ctx)
    assert cr_attempt.status == AttemptStatus.TIMED_OUT
    assert cr_attempt.completed_at is not None

    pl = ProoflineCLIProvider(binary="/bin/pl")
    pl_attempt = pl.run_review(inp, ctx)
    assert pl_attempt.status == AttemptStatus.TIMED_OUT
    assert pl_attempt.completed_at is not None

    cr_env, pl_env = captured_envs
    assert cr_env.get("CODERABBIT_API_KEY") == "cr-own-key"
    assert "OPENAI_API_KEY" not in cr_env
    assert "GITHUB_TOKEN" not in cr_env
    assert "PROOFLINE_API_KEY" not in cr_env

    assert pl_env.get("PROOFLINE_API_KEY") == "pl-own-key"
    assert "OPENAI_API_KEY" not in pl_env
    assert "GITHUB_TOKEN" not in pl_env
    assert "CODERABBIT_API_KEY" not in pl_env


@pytest.mark.parametrize("bad_stdout", ["[]", "null", '{"findings": null}', '{"findings": ["str"]}'])
def test_proofline_cli_handles_unexpected_json_shapes_without_crashing(monkeypatch, bad_stdout: str):
    real_run = subprocess.run

    def fake_run(cmd, *args, **kwargs):
        if cmd and cmd[0] == "/bin/pl":
            return subprocess.CompletedProcess(cmd, returncode=0, stdout=bad_stdout, stderr="")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr("benchmark.providers.base.subprocess.run", fake_run)
    inp = IsolatedReviewInput(
        "01",
        "Title",
        "Body",
        "",
        "base",
        "head",
        ContextMode.CODE_ONLY,
        base_files={"reports.py": "print('ok')\n"},
    )
    pl = ProoflineCLIProvider(binary="/bin/pl")
    attempt = pl.run_review(inp, AttemptContext(run_id="r-json"))
    assert attempt.status == AttemptStatus.FAILED
    assert "Invalid JSON response" in (attempt.error or "")
    assert attempt.completed_at is not None


def test_manual_import_preserves_raw_github_payload_and_validates_provenance(tmp_path: Path):
    case_01 = {c.case_id: c for c in load_cases(ROOT)}["01"]
    commit_sha = case_01.head_sha or "case-01"
    payload_file = tmp_path / "pr1.json"
    payload_file.write_text(
        json.dumps(
            {
                "repo": "u/r",
                "pr_number": 1,
                "base_sha": case_01.base_sha or "pilot/base",
                "head_sha": commit_sha,
                "reviews": [
                    {
                        "id": 9,
                        "commit_id": commit_sha,
                        "user": {"login": "proofline[bot]"},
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

    # Wrong PR ref rejected
    with pytest.raises(ValueError, match="does not match"):
        import_github_review_json(
            store=store,
            repo_root=ROOT,
            run_id="imp-bad",
            provider="proofline",
            case_id="01",
            context_mode=ContextMode.CODE_ONLY,
            payload_path=payload_file,
            pr_ref="u/r#99",
        )

    # Wrong-author / wrong-commit export rejected
    wrong_author_file = tmp_path / "wrong_author.json"
    wrong_author_file.write_text(
        json.dumps(
            {
                "reviews": [
                    {
                        "id": 10,
                        "commit_id": commit_sha,
                        "user": {"login": "coderabbitai[bot]"},
                        "state": "COMMENTED",
                        "body": "Different bot comment",
                    }
                ],
                "review_comments": [],
                "issue_comments": [],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="no attributable"):
        import_github_review_json(
            store=store,
            repo_root=ROOT,
            run_id="imp-bad2",
            provider="proofline",
            case_id="01",
            context_mode=ContextMode.CODE_ONLY,
            payload_path=wrong_author_file,
            pr_ref="u/r#1",
        )

    # In-progress placeholder review with 0 findings must NOT be imported as COMPLETED
    in_progress_file = tmp_path / "in_progress.json"
    in_progress_file.write_text(
        json.dumps(
            {
                "reviews": [
                    {
                        "id": 11,
                        "commit_id": commit_sha,
                        "user": {"login": "proofline[bot]"},
                        "state": "COMMENTED",
                        "body": "Review in progress, please wait.",
                    }
                ],
                "review_comments": [],
                "issue_comments": [],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="no attributable"):
        import_github_review_json(
            store=store,
            repo_root=ROOT,
            run_id="imp-in-progress",
            provider="proofline",
            case_id="01",
            context_mode=ContextMode.CODE_ONLY,
            payload_path=in_progress_file,
            pr_ref="u/r#1",
        )


def test_github_pr_polling_retries_do_not_repost_trigger_or_resnapshot():
    state = {"trigger_posts": 0, "poll_calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/pulls"):
            return httpx.Response(200, json=[_pr_payload()])
        if path.endswith("/issues/7/comments") and request.method == "POST":
            state["trigger_posts"] += 1
            return httpx.Response(201, json={"id": 999})
        if path.endswith("/pulls/7/reviews"):
            state["poll_calls"] += 1
            # Call 1: initial REPEAT snapshot; Call 2: transient 502; Call 3: retry succeeds with fresh review
            if state["poll_calls"] == 2:
                return httpx.Response(502, text="bad gateway")
            reviews = [
                {
                    "id": 100,
                    "commit_id": "head",
                    "user": {"login": "coderabbitai[bot]"},
                    "state": "COMMENTED",
                    "body": "Old primary review",
                }
            ]
            if state["poll_calls"] >= 3:
                reviews.append(
                    {
                        "id": 101,
                        "commit_id": "head",
                        "user": {"login": "coderabbitai[bot]"},
                        "state": "COMMENTED",
                        "body": "Fresh repeat review after retry",
                    }
                )
            return httpx.Response(200, json=reviews)
        return httpx.Response(200, json=[])

    provider = GitHubPRReviewerProvider(
        spec=GITHUB_APP_SPECS["coderabbit"],
        token="tok",
        repo_slug="u/r",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep_fn=lambda _: None,
    )
    inp = IsolatedReviewInput("01", "Title", "Body", "diff", "base", "head", ContextMode.CODE_ONLY)
    att = provider.run_review(
        inp,
        AttemptContext(
            run_id="r-rep-retry",
            run_kind=RunKind.REPEAT,
            repeat_index=1,
            retry_policy=RetryPolicy(max_retries=2),
        ),
    )
    assert att.status == AttemptStatus.COMPLETED
    assert att.retry_count == 1
    assert state["trigger_posts"] == 1
    assert [f.raw_text for f in att.findings] == ["Fresh repeat review after retry"]


def test_llm_api_provider_records_timeout_as_timed_out():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        raise httpx.ReadTimeout("request timed out", request=request)

    provider = LLMAPIReviewerProvider(
        spec=LLM_BACKEND_SPECS["openai_reviewer"],
        api_key="sk-test",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep_fn=lambda _: None,
    )
    inp = IsolatedReviewInput("01", "Title", "Body", "diff", "base", "head", ContextMode.CODE_ONLY)
    attempt = provider.run_review(inp, AttemptContext(run_id="r-timeout", timeout_seconds=5))
    assert calls["n"] == 1
    assert attempt.status == AttemptStatus.TIMED_OUT
    assert "timed out" in (attempt.error or "").lower()


def test_cli_setup_git_excludes_credentials_and_proofline_handles_bad_args_and_bool_line(monkeypatch):
    monkeypatch.setenv("PROOFLINE_API_KEY", "pl-secret-xyz")
    monkeypatch.setenv("CODERABBIT_API_KEY", "cr-secret-xyz")
    git_envs: list[dict[str, str]] = []
    real_run = subprocess.run

    def spy_run(cmd, *args, **kwargs):
        if cmd and cmd[0] == "git":
            git_envs.append(dict(kwargs.get("env") or {}))
            return real_run(cmd, *args, **kwargs)
        if cmd and cmd[0] == "/bin/pl":
            return subprocess.CompletedProcess(
                cmd,
                returncode=0,
                stdout=json.dumps({"findings": [{"file": "reports.py", "line": True, "summary": "ok"}]}),
                stderr="",
            )
        if cmd and cmd[0] == "/bin/cr":
            return subprocess.CompletedProcess(
                cmd,
                returncode=1,
                stdout="",
                stderr="error using cr-secret-xyz",
            )
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr("benchmark.providers.base.subprocess.run", spy_run)
    inp = IsolatedReviewInput(
        "01",
        "Title",
        "Body",
        "",
        "base",
        "head",
        ContextMode.CODE_ONLY,
        base_files={"reports.py": "x = 1\n"},
    )

    pl = ProoflineCLIProvider(binary="/bin/pl")
    att = pl.run_review(inp, AttemptContext(run_id="r-bool"))
    assert att.status == AttemptStatus.COMPLETED
    assert att.findings[0].line is None
    assert git_envs and all("PROOFLINE_API_KEY" not in e for e in git_envs)

    cr = CodeRabbitCLIProvider(binary="/bin/cr")
    cr_att = cr.run_review(inp, AttemptContext(run_id="r-cr-redact"))
    assert cr_att.status == AttemptStatus.FAILED
    assert "cr-secret-xyz" not in (cr_att.error or "")
    assert "[REDACTED]" in (cr_att.error or "")

    # Unmatched quote in PROOFLINE_CLI_ARGS must return FAILED instead of crashing batch
    monkeypatch.setenv("PROOFLINE_CLI_ARGS", '--flag "unclosed')
    bad_args_att = pl.run_review(inp, AttemptContext(run_id="r-bad-args"))
    assert bad_args_att.status == AttemptStatus.FAILED
    assert "Invalid PROOFLINE_CLI_ARGS" in (bad_args_att.error or "")
    assert bad_args_att.completed_at is not None


def test_llm_parser_ignores_boolean_lines_and_handles_empty_refusal_response():
    def empty_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "content_filter", "message": {"content": None, "refusal": "policy"}}]},
        )

    prov = LLMAPIReviewerProvider(
        spec=LLM_BACKEND_SPECS["openai_reviewer"],
        api_key="sk-test",
        client=httpx.Client(transport=httpx.MockTransport(empty_handler)),
        sleep_fn=lambda _: None,
    )
    inp = IsolatedReviewInput("01", "Title", "Body", "diff", "base", "head", ContextMode.CODE_ONLY)
    failed = prov.run_review(inp, AttemptContext(run_id="r-empty"))
    assert failed.status == AttemptStatus.FAILED
    assert "content_filter" in (failed.error or "")

    def bool_line_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "verdict": "comment",
                                    "findings": [{"file_path": "reports.py", "line": True, "summary": "Bug"}],
                                }
                            )
                        }
                    }
                ]
            },
        )

    prov_bool = LLMAPIReviewerProvider(
        spec=LLM_BACKEND_SPECS["openai_reviewer"],
        api_key="sk-test",
        client=httpx.Client(transport=httpx.MockTransport(bool_line_handler)),
        sleep_fn=lambda _: None,
    )
    ok = prov_bool.run_review(inp, AttemptContext(run_id="r-bool-llm"))
    assert ok.status == AttemptStatus.COMPLETED
    assert ok.findings[0].line is None


def test_github_pr_polling_follows_pagination():
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/pulls"):
            return httpx.Response(200, json=[_pr_payload()])
        if path.endswith("/pulls/7/reviews"):
            page = int(request.url.params.get("page", "1"))
            if page == 1:
                return httpx.Response(
                    200,
                    json=[{"id": i, "commit_id": "head", "user": {"login": "other"}, "state": "COMMENTED", "body": "x"} for i in range(1, 101)],
                )
            return httpx.Response(
                200,
                json=[{"id": 101, "commit_id": "head", "user": {"login": "proofline[bot]"}, "state": "CHANGES_REQUESTED", "body": "Found on page 2"}],
            )
        return httpx.Response(200, json=[])

    provider = GitHubPRReviewerProvider(
        spec=GITHUB_APP_SPECS["proofline"],
        token="tok",
        repo_slug="u/r",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep_fn=lambda _: None,
    )
    inp = IsolatedReviewInput("01", "Title", "Body", "diff", "base", "head", ContextMode.CODE_ONLY)
    att = provider.run_review(inp, AttemptContext(run_id="r-page"))
    assert att.status == AttemptStatus.COMPLETED
    assert [f.raw_text for f in att.findings] == ["Found on page 2"]


def test_manual_import_fallback_findings_reject_boolean_lines(tmp_path: Path):
    case_01 = {c.case_id: c for c in load_cases(ROOT)}["01"]
    commit_sha = case_01.head_sha or "case-01"
    payload_file = tmp_path / "fallback.json"
    payload_file.write_text(
        json.dumps(
            {
                "base_sha": case_01.base_sha or "pilot/base",
                "head_sha": commit_sha,
                "reviews": [],
                "review_comments": [],
                "issue_comments": [],
                "findings": [
                    {
                        "file_path": "reports.py",
                        "line": True,
                        "severity": "high",
                        "summary": "Fallback finding with bool line",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    store = BenchmarkStore(tmp_path / "bench.sqlite")
    att = import_github_review_json(
        store=store,
        repo_root=ROOT,
        run_id="imp-bool",
        provider="custom_provider",
        case_id="01",
        context_mode=ContextMode.CODE_ONLY,
        payload_path=payload_file,
        pr_ref="u/r#1",
    )
    assert att.status == AttemptStatus.COMPLETED
    assert att.findings[0].line is None
