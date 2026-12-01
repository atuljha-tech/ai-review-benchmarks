"""Tests for case loading, anti-leakage context isolation, and GitHub provisioning guards."""

import io
import json
from pathlib import Path
import subprocess
import httpx
import pytest

from benchmark.cases import (
    APP_ONLY_FILES,
    assert_no_leakage,
    build_isolated_input,
    load_base_files,
    load_cases,
)
from benchmark.github_provision import (
    ensure_private_repo,
    open_case_prs,
    push_isolated_pilot_branches,
)
from benchmark.models import ContextMode, IsolatedReviewInput

ROOT = Path(__file__).resolve().parents[1]


def test_load_cases_and_isolation():
    cases = load_cases(ROOT)
    assert [c.case_id for c in cases] == ["01", "02", "03", "04", "05", "06", "07", "08"]

    for case in cases:
        payload = build_isolated_input(case, ContextMode.CODE_ONLY, repo_root=ROOT)
        assert set(payload.base_files.keys()) == set(APP_ONLY_FILES)
        assert "Deployment Snapshot" not in payload.body
        assert "TRUE_POSITIVE" not in payload.diff
        # Baseline files must preserve trailing newlines for clean git apply
        for name, content in payload.base_files.items():
            assert content.endswith("\n"), f"{name} lost trailing newline"

        if case.has_snapshot:
            snap_payload = build_isolated_input(case, ContextMode.WITH_SNAPSHOT, repo_root=ROOT)
            assert "## Deployment Snapshot" in snap_payload.body
        else:
            with pytest.raises(ValueError):
                build_isolated_input(case, ContextMode.WITH_SNAPSHOT, repo_root=ROOT)


def test_leakage_guardrail_rejects_hidden_files_markers_and_bad_patches():
    bad_file = IsolatedReviewInput(
        case_id="01",
        title="Test",
        body="Body",
        diff="",
        base_sha="a",
        head_sha="b",
        context_mode=ContextMode.CODE_ONLY,
        base_files={"docs/protocol.md": "secret"},
    )
    with pytest.raises(AssertionError):
        assert_no_leakage(bad_file)

    bad_marker = IsolatedReviewInput(
        case_id="01",
        title="Test",
        body="See answer key here",
        diff="",
        base_sha="a",
        head_sha="b",
        context_mode=ContextMode.CODE_ONLY,
        base_files={"reports.py": "pass"},
    )
    with pytest.raises(AssertionError):
        assert_no_leakage(bad_marker)

    bad_base_content = IsolatedReviewInput(
        case_id="01",
        title="Test",
        body="Body",
        diff="",
        base_sha="a",
        head_sha="b",
        context_mode=ContextMode.CODE_ONLY,
        base_files={"README.md": "See docs/protocol.md for grading"},
    )
    with pytest.raises(AssertionError):
        assert_no_leakage(bad_base_content)

    bad_commit_field = IsolatedReviewInput(
        case_id="01",
        title="Test",
        body="Body",
        diff="",
        base_sha="answer key ref",
        head_sha="b",
        context_mode=ContextMode.CODE_ONLY,
        base_files={"reports.py": "pass\n"},
    )
    with pytest.raises(AssertionError):
        assert_no_leakage(bad_commit_field)

    bad_patch_path = IsolatedReviewInput(
        case_id="01",
        title="Test",
        body="Body",
        diff="diff --git a/docs/protocol.md b/docs/protocol.md\n--- a/docs/protocol.md\n+++ b/docs/protocol.md\n",
        base_sha="a",
        head_sha="b",
        context_mode=ContextMode.CODE_ONLY,
        base_files={"reports.py": "pass\n"},
    )
    with pytest.raises(AssertionError):
        assert_no_leakage(bad_patch_path)

    traversal_patch = IsolatedReviewInput(
        case_id="01",
        title="Test",
        body="Body",
        diff="--- ../secret.txt\n+++ ../secret.txt\n",
        base_sha="a",
        head_sha="b",
        context_mode=ContextMode.CODE_ONLY,
        base_files={"reports.py": "pass\n"},
    )
    with pytest.raises(AssertionError):
        assert_no_leakage(traversal_patch)


def test_load_base_files_rejects_non_app_commit_and_never_uses_benchmark_readme(tmp_path: Path):
    # Create a fake git repo with benchmark files at HEAD (no pilot/base ref)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.invalid"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
    (tmp_path / "README.md").write_text("Benchmark README with docs/protocol.md\n", encoding="utf-8")
    (tmp_path / "reports.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "cases" / "01").mkdir(parents=True)
    (tmp_path / "cases" / "01" / "title.txt").write_text("T\n", encoding="utf-8")
    (tmp_path / "cases" / "01" / "body.md").write_text("B\n", encoding="utf-8")
    (tmp_path / "cases" / "01" / "change.patch").write_text("", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "bench"], cwd=tmp_path, check=True)

    # load_cases must NOT fall back to HEAD
    cases = load_cases(tmp_path)
    assert cases[0].base_sha == ""

    # Passing HEAD explicitly to load_base_files must reject non-app files
    with pytest.raises(AssertionError):
        load_base_files(tmp_path, "HEAD")

    # Fallback without base_sha must NOT load benchmark README.md when docs/report-service.md is absent
    fallback = load_base_files(tmp_path, None)
    assert "README.md" not in fallback
    assert fallback["reports.py"] == "x = 1\n"


def test_ensure_private_repo_rejects_public_repo(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/owner/public-repo":
            return httpx.Response(200, json={"name": "public-repo", "private": False, "visibility": "public"})
        return httpx.Response(404)

    orig_client = httpx.Client

    def fake_client(*args, **kwargs):
        return orig_client(transport=httpx.MockTransport(handler))

    monkeypatch.setattr("benchmark.github_provision.httpx.Client", fake_client)
    with pytest.raises(RuntimeError, match="non-private"):
        ensure_private_repo("tok", "owner", "public-repo")


def test_push_isolated_pilot_branches_uses_askpass_and_blocks_non_app_history(tmp_path: Path, monkeypatch):
    # Build a repo where pilot/01 is branched off main (which has cases/01/secret)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.invalid"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
    (tmp_path / "reports.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "console.py").write_text("y = 1\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("app\n", encoding="utf-8")
    (tmp_path / "migrations").mkdir()
    (tmp_path / "migrations" / "001_initial.sql").write_text("CREATE TABLE t(id INT);\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=tmp_path, check=True)
    subprocess.run(["git", "branch", "pilot/base"], cwd=tmp_path, check=True)

    # Pollute pilot/01 with a non-app commit in its history
    (tmp_path / "cases" / "01").mkdir(parents=True)
    (tmp_path / "cases" / "01" / "title.txt").write_text("Title\n", encoding="utf-8")
    (tmp_path / "cases" / "01" / "body.md").write_text("Body\n", encoding="utf-8")
    (tmp_path / "cases" / "01" / "change.patch").write_text("", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "leaked"], cwd=tmp_path, check=True)
    subprocess.run(["git", "branch", "pilot/01"], cwd=tmp_path, check=True)

    with pytest.raises(RuntimeError, match="non-app file"):
        push_isolated_pilot_branches(tmp_path, "owner", "repo", "ghp_supersecret")

    # Now test clean repo where git push fails: token must NOT be in args or error message
    clean_repo = tmp_path / "clean"
    clean_repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=clean_repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.invalid"], cwd=clean_repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=clean_repo, check=True)
    (clean_repo / "reports.py").write_text("x = 1\n", encoding="utf-8")
    (clean_repo / "console.py").write_text("y = 1\n", encoding="utf-8")
    (clean_repo / "README.md").write_text("app\n", encoding="utf-8")
    (clean_repo / "migrations").mkdir()
    (clean_repo / "migrations" / "001_initial.sql").write_text("CREATE TABLE t(id INT);\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=clean_repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=clean_repo, check=True)
    subprocess.run(["git", "branch", "pilot/base"], cwd=clean_repo, check=True)
    subprocess.run(["git", "branch", "pilot/01"], cwd=clean_repo, check=True)
    (clean_repo / "cases" / "01").mkdir(parents=True)
    (clean_repo / "cases" / "01" / "title.txt").write_text("Title\n", encoding="utf-8")
    (clean_repo / "cases" / "01" / "body.md").write_text("Body\n", encoding="utf-8")
    (clean_repo / "cases" / "01" / "change.patch").write_text("", encoding="utf-8")

    real_run = subprocess.run
    seen_push_cmd = []
    seen_push_env = {}

    def spy_run(cmd, *args, **kwargs):
        if "push" in cmd:
            seen_push_cmd.extend(cmd)
            seen_push_env.update(kwargs.get("env") or {})
            return subprocess.CompletedProcess(
                cmd,
                returncode=1,
                stdout="",
                stderr="fatal: auth failed for ghp_secret123",
            )
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr("benchmark.github_provision.subprocess.run", spy_run)
    with pytest.raises(RuntimeError) as exc_info:
        push_isolated_pilot_branches(clean_repo, "owner", "repo", "ghp_secret123")

    assert "ghp_secret123" not in " ".join(seen_push_cmd)
    assert "GIT_ASKPASS" in seen_push_env
    assert seen_push_env.get("BENCH_GITHUB_TOKEN") == "ghp_secret123"
    assert "ghp_secret123" not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)


def test_verify_isolated_history_blocks_grading_blobs_and_commit_messages(tmp_path: Path):
    # Repo 1: app-only filename (README.md) containing forbidden grading marker
    r1 = tmp_path / "r1"
    r1.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=r1, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.invalid"], cwd=r1, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=r1, check=True)
    (r1 / "README.md").write_text("See docs/protocol.md answer key\n", encoding="utf-8")
    (r1 / "reports.py").write_text("x = 1\n", encoding="utf-8")
    (r1 / "console.py").write_text("y = 1\n", encoding="utf-8")
    (r1 / "migrations").mkdir()
    (r1 / "migrations" / "001_initial.sql").write_text("CREATE TABLE t(id INT);\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=r1, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=r1, check=True)
    subprocess.run(["git", "branch", "pilot/base"], cwd=r1, check=True)
    subprocess.run(["git", "branch", "pilot/01"], cwd=r1, check=True)
    (r1 / "cases" / "01").mkdir(parents=True)
    (r1 / "cases" / "01" / "title.txt").write_text("Title\n", encoding="utf-8")
    (r1 / "cases" / "01" / "body.md").write_text("Body\n", encoding="utf-8")
    (r1 / "cases" / "01" / "change.patch").write_text("", encoding="utf-8")

    with pytest.raises(RuntimeError, match="forbidden grading marker"):
        push_isolated_pilot_branches(r1, "owner", "repo", "tok")

    # Repo 2: clean files, but commit message contains forbidden marker
    r2 = tmp_path / "r2"
    r2.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=r2, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.invalid"], cwd=r2, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=r2, check=True)
    (r2 / "README.md").write_text("Clean app readme\n", encoding="utf-8")
    (r2 / "reports.py").write_text("x = 1\n", encoding="utf-8")
    (r2 / "console.py").write_text("y = 1\n", encoding="utf-8")
    (r2 / "migrations").mkdir()
    (r2 / "migrations" / "001_initial.sql").write_text("CREATE TABLE t(id INT);\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=r2, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "Add TRUE_POSITIVE grading note"], cwd=r2, check=True)
    subprocess.run(["git", "branch", "pilot/base"], cwd=r2, check=True)
    subprocess.run(["git", "branch", "pilot/01"], cwd=r2, check=True)
    (r2 / "cases" / "01").mkdir(parents=True)
    (r2 / "cases" / "01" / "title.txt").write_text("Title\n", encoding="utf-8")
    (r2 / "cases" / "01" / "body.md").write_text("Body\n", encoding="utf-8")
    (r2 / "cases" / "01" / "change.patch").write_text("", encoding="utf-8")

    with pytest.raises(RuntimeError, match="commit message"):
        push_isolated_pilot_branches(r2, "owner", "repo", "tok")


def test_ensure_private_repo_rejects_dirty_reused_private_repo(monkeypatch):
    def dirty_branch_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/owner/dirty":
            return httpx.Response(200, json={"name": "dirty", "private": True, "visibility": "private"})
        if request.url.path.endswith("/tags"):
            return httpx.Response(200, json=[])
        if request.url.path.endswith("/branches"):
            return httpx.Response(200, json=[{"name": "main", "commit": {"sha": "abc"}}])
        if request.url.path.endswith("/pulls"):
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    orig_client = httpx.Client
    monkeypatch.setattr(
        "benchmark.github_provision.httpx.Client",
        lambda *a, **kw: orig_client(transport=httpx.MockTransport(dirty_branch_handler)),
    )
    with pytest.raises(RuntimeError, match="unexpected remote branch 'main'"):
        ensure_private_repo("tok", "owner", "dirty", expected_branches={"pilot/base": "sha1"})

    def tagged_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/owner/tagged":
            return httpx.Response(200, json={"name": "tagged", "private": True, "visibility": "private"})
        if request.url.path.endswith("/tags"):
            return httpx.Response(200, json=[{"name": "v1.0"}])
        return httpx.Response(200, json=[])

    monkeypatch.setattr(
        "benchmark.github_provision.httpx.Client",
        lambda *a, **kw: orig_client(transport=httpx.MockTransport(tagged_handler)),
    )
    with pytest.raises(RuntimeError, match="tags"):
        ensure_private_repo("tok", "owner", "tagged", expected_branches={"pilot/base": "sha1"})


def test_open_case_prs_validates_payloads_before_creating_repo_or_pushing(tmp_path: Path, monkeypatch):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.invalid"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
    (tmp_path / "README.md").write_text("app\n", encoding="utf-8")
    (tmp_path / "reports.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "console.py").write_text("y = 1\n", encoding="utf-8")
    (tmp_path / "migrations").mkdir()
    (tmp_path / "migrations" / "001_initial.sql").write_text("CREATE TABLE t(id INT);\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=tmp_path, check=True)
    subprocess.run(["git", "branch", "pilot/base"], cwd=tmp_path, check=True)
    subprocess.run(["git", "branch", "pilot/01"], cwd=tmp_path, check=True)

    # Invalid patch touching non-app file in cases/01/change.patch
    (tmp_path / "cases" / "01").mkdir(parents=True)
    (tmp_path / "cases" / "01" / "title.txt").write_text("Title\n", encoding="utf-8")
    (tmp_path / "cases" / "01" / "body.md").write_text("Body\n", encoding="utf-8")
    (tmp_path / "cases" / "01" / "change.patch").write_text(
        "--- a/docs/protocol.md\n+++ b/docs/protocol.md\n",
        encoding="utf-8",
    )

    remote_calls: list[str] = []
    monkeypatch.setattr(
        "benchmark.github_provision.ensure_private_repo",
        lambda *a, **kw: remote_calls.append("ensure_private_repo"),
    )
    monkeypatch.setattr(
        "benchmark.github_provision._push_verified_bare_repo",
        lambda *a, **kw: remote_calls.append("push"),
    )

    with pytest.raises(AssertionError, match="Non-app file referenced in patch"):
        open_case_prs(tmp_path, "owner", "repo", token="tok")
    assert remote_calls == []
