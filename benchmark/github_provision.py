"""Provision isolated per-provider GitHub repositories and clean PRs from pilot branches."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import subprocess
import tempfile
from typing import Any
import httpx

from benchmark.cases import (
    APP_ONLY_FILES,
    build_isolated_input,
    is_allowed_app_path,
    load_cases,
)
from benchmark.models import ContextMode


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


def ensure_private_repo(token: str, owner: str, repo_name: str) -> dict[str, Any]:
    """Create a private GitHub repository under the authenticated user or org if absent."""
    with httpx.Client() as client:
        probe = client.get(
            f"https://api.github.com/repos/{owner}/{repo_name}",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
            timeout=20.0,
        )
        if probe.status_code == 200:
            return _require_private_repo_payload(probe.json(), owner, repo_name)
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
    """Verify every reachable commit in the isolated bare repo contains strictly app-only files."""
    rev_out = subprocess.check_output(
        ["git", "-C", str(bare_repo), "rev-list", "--all"],
        text=True,
    )
    commits = [line.strip() for line in rev_out.splitlines() if line.strip()]
    if not commits:
        raise RuntimeError("Isolated repository has no commits to push.")

    for commit in commits:
        tree_out = subprocess.check_output(
            ["git", "-C", str(bare_repo), "ls-tree", "-r", "--name-only", commit],
            text=True,
        )
        for entry in tree_out.splitlines():
            if not entry:
                continue
            if commit == base_sha:
                allowed = entry in APP_ONLY_FILES
            else:
                allowed = is_allowed_app_path(entry)
            if not allowed:
                raise RuntimeError(
                    f"Refusing to push commit {commit}: non-app file '{entry}' detected in Git history."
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


def push_isolated_pilot_branches(
    repo_root: Path,
    owner: str,
    repo_name: str,
    token: str,
    include_snapshot_branches: bool = True,
) -> dict[str, str]:
    """Push ONLY pilot/base and pilot/01..08 commits to an isolated repo (never main/cases/answers)."""
    remote_url = f"https://github.com/{owner}/{repo_name}.git"
    cases = load_cases(repo_root)
    if not cases:
        raise RuntimeError("No benchmark cases found to provision.")
    pushed_shas: dict[str, str] = {}

    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        bare = td_path / "isolated.git"
        subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
        base_sha = cases[0].base_sha
        if not base_sha:
            raise RuntimeError("Could not resolve pilot/base SHA in local repository.")

        # Fetch exact pilot objects from local repo without any main/benchmark history
        fetch_specs = [f"{base_sha}:refs/heads/pilot/base"]
        for c in cases:
            if not c.head_sha:
                raise RuntimeError(f"Could not resolve {c.branch_name} SHA in local repository.")
            fetch_specs.append(f"{c.head_sha}:refs/heads/{c.branch_name}")
            pushed_shas[c.branch_name] = c.head_sha
            if include_snapshot_branches and c.has_snapshot:
                fetch_specs.append(f"{c.head_sha}:refs/heads/{c.branch_name}-snapshot")
                pushed_shas[f"{c.branch_name}-snapshot"] = c.head_sha

        subprocess.run(["git", "-C", str(bare), "fetch", "-q", str(repo_root), *fetch_specs], check=True)
        _verify_isolated_history(bare, base_sha)
        subprocess.run(["git", "-C", str(bare), "symbolic-ref", "HEAD", "refs/heads/pilot/base"], check=True)

        askpass = _build_git_askpass(td_path)
        push_env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": td,
            "GIT_ASKPASS": str(askpass),
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "BENCH_GITHUB_TOKEN": token,
        }
        proc = subprocess.run(
            [
                "git",
                "-C",
                str(bare),
                "-c",
                "credential.helper=",
                "push",
                "--force",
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
        pushed_shas["pilot/base"] = base_sha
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
    ensure_private_repo(tok, owner, repo_name)
    shas = push_isolated_pilot_branches(
        repo_root, owner, repo_name, tok, include_snapshot_branches=include_snapshot_prs
    )
    cases = load_cases(repo_root)
    results: list[ProvisionedPR] = []

    with httpx.Client() as client:
        for case in cases:
            modes = [ContextMode.CODE_ONLY]
            if include_snapshot_prs and case.has_snapshot:
                modes.append(ContextMode.WITH_SNAPSHOT)
            for mode in modes:
                payload = build_isolated_input(case, mode, repo_root=None)
                branch = (
                    case.branch_name
                    if mode == ContextMode.CODE_ONLY
                    else f"{case.branch_name}-snapshot"
                )
                existing = _github_request(
                    client,
                    tok,
                    "GET",
                    f"/repos/{owner}/{repo_name}/pulls",
                    params={"state": "open", "head": f"{owner}:{branch}"},
                )
                if existing:
                    pr = existing[0]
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
