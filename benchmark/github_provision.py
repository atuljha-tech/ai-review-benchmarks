"""Provision isolated per-provider GitHub repositories and clean PRs from pilot branches."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any
import httpx

from benchmark.cases import (
    APP_ONLY_FILES,
    build_isolated_input,
    find_forbidden_marker,
    is_allowed_app_path,
    load_cases,
)
from benchmark.models import CaseSpec, ContextMode, IsolatedReviewInput
from benchmark.providers.github_pr import _verify_pr_matches_input

_PILOT_BRANCH_RE = re.compile(r"^(?:pilot/base|pilot/[0-9]{2}(?:-snapshot)?)$")


@dataclass(frozen=True)
class ProvisionedPR:
    case_id: str
    context_mode: str
    pr_number: int
    pr_url: str
    head_branch: str
    head_sha: str
    base_sha: str


def _github_request(
    client: httpx.Client,
    token: str,
    method: str,
    path: str,
    **kwargs: Any,
) -> Any:
    resp = client.request(
        method,
        f"https://api.github.com{path}",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        timeout=30.0,
        **kwargs,
    )
    resp.raise_for_status()
    return resp.json() if resp.content else None


def _require_private_repo_payload(repo_data: dict[str, Any], owner: str, repo_name: str) -> dict[str, Any]:
    is_private = repo_data.get("private") is True
    visibility = repo_data.get("visibility")
    if not is_private or (visibility is not None and visibility != "private"):
        raise RuntimeError(
            f"Refusing to provision benchmark cases into non-private repository {owner}/{repo_name}."
        )
    return repo_data


def _github_get_all_pages(
    client: httpx.Client,
    token: str,
    path: str,
    params: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    page = 1
    while True:
        batch = _github_request(
            client,
            token,
            "GET",
            path,
            params={**(params or {}), "per_page": 100, "page": page},
        )
        if not isinstance(batch, list):
            break
        items.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return items


def _verify_remote_repo_clean(
    client: httpx.Client,
    token: str,
    owner: str,
    repo_name: str,
    expected_branches: dict[str, str] | None = None,
) -> None:
    """Verify an existing private repo contains no tags, unexpected branches, or non-pilot PRs."""
    tags = _github_request(
        client,
        token,
        "GET",
        f"/repos/{owner}/{repo_name}/tags",
        params={"per_page": 1},
    )
    if tags:
        raise RuntimeError(
            f"Refusing to reuse {owner}/{repo_name}: remote repository already contains tags."
        )

    branches = _github_get_all_pages(client, token, f"/repos/{owner}/{repo_name}/branches")
    for branch in branches:
        bname = str(branch.get("name") or "")
        bsha = str((branch.get("commit") or {}).get("sha") or "")
        if expected_branches is not None:
            if bname not in expected_branches:
                raise RuntimeError(
                    f"Refusing to reuse {owner}/{repo_name}: unexpected remote branch '{bname}'."
                )
            if bsha != expected_branches[bname]:
                raise RuntimeError(
                    f"Refusing to reuse {owner}/{repo_name}: remote branch '{bname}' SHA '{bsha}' "
                    f"does not match verified SHA '{expected_branches[bname]}'."
                )
        elif not _PILOT_BRANCH_RE.fullmatch(bname):
            raise RuntimeError(
                f"Refusing to reuse {owner}/{repo_name}: unexpected remote branch '{bname}'."
            )

    pulls = _github_get_all_pages(
        client,
        token,
        f"/repos/{owner}/{repo_name}/pulls",
        params={"state": "all"},
    )
    for pr in pulls:
        base_ref = str((pr.get("base") or {}).get("ref") or "")
        head_ref = str((pr.get("head") or {}).get("ref") or "")
        head_valid = (
            head_ref in expected_branches
            if expected_branches is not None
            else bool(_PILOT_BRANCH_RE.fullmatch(head_ref))
        )
        if base_ref != "pilot/base" or not head_valid:
            raise RuntimeError(
                f"Refusing to reuse {owner}/{repo_name}: existing PR #{pr.get('number')} "
                f"({head_ref} -> {base_ref}) is outside isolated pilot branches."
            )


def ensure_private_repo(
    token: str,
    owner: str,
    repo_name: str,
    expected_branches: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Create a private GitHub repository under the authenticated user or org if absent."""
    with httpx.Client() as client:
        probe = client.get(
            f"https://api.github.com/repos/{owner}/{repo_name}",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
            timeout=20.0,
        )
        if probe.status_code == 200:
            repo_data = _require_private_repo_payload(probe.json(), owner, repo_name)
            _verify_remote_repo_clean(client, token, owner, repo_name, expected_branches)
            return repo_data
        if probe.status_code != 404:
            probe.raise_for_status()

        me = _github_request(client, token, "GET", "/user")
        payload = {
            "name": repo_name,
            "private": True,
            "description": "Isolated AI review benchmark fixture (app-only pilot branches)",
            "auto_init": False,
        }
        if me["login"].lower() == owner.lower():
            created = _github_request(client, token, "POST", "/user/repos", json=payload)
        else:
            created = _github_request(client, token, "POST", f"/orgs/{owner}/repos", json=payload)
        return _require_private_repo_payload(created, owner, repo_name)


def _verify_isolated_history(bare_repo: Path, base_sha: str) -> None:
    """Verify every reachable commit (message, tree paths, and blob contents) is grading-free."""
    rev_out = subprocess.check_output(
        ["git", "-C", str(bare_repo), "rev-list", "--all"],
        text=True,
    )
    commits = [line.strip() for line in rev_out.splitlines() if line.strip()]
    if not commits:
        raise RuntimeError("Isolated repository has no commits to push.")

    for commit in commits:
        msg = subprocess.check_output(
            ["git", "-C", str(bare_repo), "show", "-s", "--format=%B", commit],
            text=True,
        )
        msg_marker = find_forbidden_marker(msg)
        if msg_marker is not None:
            raise RuntimeError(
                f"Refusing to push commit {commit}: forbidden grading marker '{msg_marker}' in commit message."
            )

        tree_out = subprocess.check_output(
            ["git", "-C", str(bare_repo), "ls-tree", "-r", "--name-only", commit],
            text=True,
        )
        for entry in tree_out.splitlines():
            if not entry:
                continue
            allowed = entry in APP_ONLY_FILES if commit == base_sha else is_allowed_app_path(entry)
            if not allowed:
                raise RuntimeError(
                    f"Refusing to push commit {commit}: non-app file '{entry}' detected in Git history."
                )
            blob_bytes = subprocess.check_output(
                ["git", "-C", str(bare_repo), "cat-file", "-p", f"{commit}:{entry}"],
            )
            blob_text = blob_bytes.decode("utf-8", errors="replace")
            blob_marker = find_forbidden_marker(blob_text)
            if blob_marker is not None:
                raise RuntimeError(
                    f"Refusing to push commit {commit}: forbidden grading marker '{blob_marker}' in '{entry}'."
                )


def _build_git_askpass(work_dir: Path) -> Path:
    askpass = work_dir / "git-askpass.sh"
    askpass.write_text(
        "#!/bin/sh\n"
        "case \"$1\" in\n"
        "  Username*|username*) printf '%s\\n' 'x-access-token' ;;\n"
        "  *) printf '%s\\n' \"$BENCH_GITHUB_TOKEN\" ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    askpass.chmod(0o700)
    return askpass


def _prepare_verified_bare_repo(
    repo_root: Path,
    cases: list[CaseSpec],
    bare_dir: Path,
    include_snapshot_branches: bool = True,
) -> dict[str, str]:
    """Fetch pilot branches into a bare repo and verify full reachable history before any remote action."""
    if not cases:
        raise RuntimeError("No benchmark cases found to provision.")
    base_sha = cases[0].base_sha
    if not base_sha:
        raise RuntimeError("Could not resolve pilot/base SHA in local repository.")

    shas: dict[str, str] = {"pilot/base": base_sha}
    fetch_specs = [f"{base_sha}:refs/heads/pilot/base"]
    for c in cases:
        if not c.head_sha:
            raise RuntimeError(f"Could not resolve {c.branch_name} SHA in local repository.")
        fetch_specs.append(f"{c.head_sha}:refs/heads/{c.branch_name}")
        shas[c.branch_name] = c.head_sha
        if include_snapshot_branches and c.has_snapshot:
            fetch_specs.append(f"{c.head_sha}:refs/heads/{c.branch_name}-snapshot")
            shas[f"{c.branch_name}-snapshot"] = c.head_sha

    subprocess.run(["git", "init", "--bare", "-q", str(bare_dir)], check=True)
    subprocess.run(["git", "-C", str(bare_dir), "fetch", "-q", str(repo_root), *fetch_specs], check=True)
    _verify_isolated_history(bare_dir, base_sha)
    subprocess.run(["git", "-C", str(bare_dir), "symbolic-ref", "HEAD", "refs/heads/pilot/base"], check=True)
    return shas


def _push_verified_bare_repo(
    bare_dir: Path,
    work_dir: Path,
    owner: str,
    repo_name: str,
    token: str,
) -> None:
    remote_url = f"https://github.com/{owner}/{repo_name}.git"
    askpass = _build_git_askpass(work_dir)
    push_env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(work_dir),
        "GIT_ASKPASS": str(askpass),
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "BENCH_GITHUB_TOKEN": token,
    }
    proc = subprocess.run(
        [
            "git",
            "-C",
            str(bare_dir),
            "-c",
            "credential.helper=",
            "push",
            "--force",
            "--prune",
            remote_url,
            "refs/heads/*:refs/heads/*",
        ],
        env=push_env,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raw_err = (proc.stderr or proc.stdout or "git push failed").strip()
        safe_err = raw_err.replace(token, "[REDACTED]") if token else raw_err
        raise RuntimeError(
            f"Git push to {owner}/{repo_name} failed (exit {proc.returncode}): {safe_err}"
        )


def push_isolated_pilot_branches(
    repo_root: Path,
    owner: str,
    repo_name: str,
    token: str,
    include_snapshot_branches: bool = True,
) -> dict[str, str]:
    """Push ONLY pilot/base and pilot/01..08 commits to an isolated repo (never main/cases/answers)."""
    cases = load_cases(repo_root)
    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        bare = td_path / "isolated.git"
        pushed_shas = _prepare_verified_bare_repo(
            repo_root,
            cases,
            bare,
            include_snapshot_branches=include_snapshot_branches,
        )
        ensure_private_repo(token, owner, repo_name, expected_branches=pushed_shas)
        _push_verified_bare_repo(bare, td_path, owner, repo_name, token)
    return pushed_shas


def open_case_prs(
    repo_root: Path,
    owner: str,
    repo_name: str,
    token: str | None = None,
    include_snapshot_prs: bool = True,
) -> list[ProvisionedPR]:
    """Ensure identical isolated PRs exist for cases 01..08 (plus 04-06 with_snapshot PRs)."""
    tok = token or os.environ.get("GITHUB_TOKEN", "")
    if not tok:
        raise RuntimeError("GITHUB_TOKEN is required to provision GitHub repositories and PRs.")

    cases = load_cases(repo_root)
    planned: list[tuple[CaseSpec, ContextMode, IsolatedReviewInput, str]] = []
    for case in cases:
        modes = [ContextMode.CODE_ONLY]
        if include_snapshot_prs and case.has_snapshot:
            modes.append(ContextMode.WITH_SNAPSHOT)
        for mode in modes:
            payload = build_isolated_input(case, mode, repo_root=repo_root)
            branch = (
                case.branch_name
                if mode == ContextMode.CODE_ONLY
                else f"{case.branch_name}-snapshot"
            )
            planned.append((case, mode, payload, branch))

    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        bare = td_path / "isolated.git"
        shas = _prepare_verified_bare_repo(
            repo_root,
            cases,
            bare,
            include_snapshot_branches=include_snapshot_prs,
        )
        ensure_private_repo(tok, owner, repo_name, expected_branches=shas)
        _push_verified_bare_repo(bare, td_path, owner, repo_name, tok)

    results: list[ProvisionedPR] = []
    with httpx.Client() as client:
        for case, mode, payload, branch in planned:
            existing = _github_request(
                client,
                tok,
                "GET",
                f"/repos/{owner}/{repo_name}/pulls",
                params={"state": "open", "head": f"{owner}:{branch}"},
            )
            if existing:
                pr = existing[0]
                _verify_pr_matches_input(pr, payload)
            else:
                pr = _github_request(
                    client,
                    tok,
                    "POST",
                    f"/repos/{owner}/{repo_name}/pulls",
                    json={
                        "title": payload.title,
                        "body": payload.body,
                        "head": branch,
                        "base": "pilot/base",
                    },
                )
                _verify_pr_matches_input(pr, payload)
            results.append(
                ProvisionedPR(
                    case_id=case.case_id,
                    context_mode=mode.value,
                    pr_number=pr["number"],
                    pr_url=pr["html_url"],
                    head_branch=branch,
                    head_sha=shas[branch],
                    base_sha=shas["pilot/base"],
                )
            )
    return results
