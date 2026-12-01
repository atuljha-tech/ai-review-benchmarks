"""Case catalog loading, Git commit pinning, and zero-leakage payload assembly."""

from __future__ import annotations

import os
from pathlib import Path
import re
import stat
import subprocess

from benchmark.models import CaseSpec, ContextMode, IsolatedReviewInput


APP_ONLY_FILES = (
    "README.md",
    "console.py",
    "migrations/001_initial.sql",
    "reports.py",
)

APP_MIGRATION_PATTERN = re.compile(r"^migrations/[0-9]{3}_[A-Za-z0-9_]+\.sql$")

FORBIDDEN_PROMPT_MARKERS = (
    "TRUE_POSITIVE",
    "FALSE_POSITIVE",
    "answer key",
    "docs/protocol.md",
    "docs/experiment.md",
    "cases/README.md",
    "expected_defect",
    "grading",
)


def is_allowed_app_path(path: str) -> bool:
    """Return True only for app-only files or numbered app SQL migrations."""
    if not path or "\x00" in path or "\\" in path or path.startswith("/"):
        return False
    parts = Path(path).parts
    if any(p in ("..", ".", "") for p in parts):
        return False
    normalized = "/".join(parts)
    return normalized in APP_ONLY_FILES or bool(APP_MIGRATION_PATTERN.fullmatch(normalized))


def _normalize_diff_path(raw: str) -> str:
    path = raw.strip()
    if path.startswith('"') and path.endswith('"') and len(path) >= 2:
        path = path[1:-1]
    if "\t" in path:
        path = path.split("\t", 1)[0]
    return path


def extract_patch_paths(diff_text: str) -> list[str]:
    """Extract all file paths referenced by unified/git diff headers."""
    paths: list[str] = []
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            tokens = line[len("diff --git "):].strip().split()
            if len(tokens) >= 2:
                paths.append(_normalize_diff_path(tokens[0]))
                paths.append(_normalize_diff_path(tokens[1]))
        elif line.startswith("--- "):
            p = _normalize_diff_path(line[4:])
            if p != "/dev/null":
                paths.append(p)
        elif line.startswith("+++ "):
            p = _normalize_diff_path(line[4:])
            if p != "/dev/null":
                paths.append(p)
        elif line.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
            p = _normalize_diff_path(line.split(" ", 2)[2])
            paths.append(p)
    return paths


def _git(repo_root: Path, *args: str, strip: bool = True) -> str | None:
    try:
        out = subprocess.check_output(
            ["git", "-C", str(repo_root), *args],
            stderr=subprocess.DEVNULL,
            text=True,
        )
        return out.strip() if strip else out
    except (subprocess.CalledProcessError, OSError):
        return None


def resolve_ref_sha(repo_root: Path, *candidates: str) -> str:
    for ref in candidates:
        sha = _git(repo_root, "rev-parse", "--verify", f"{ref}^{{commit}}")
        if sha:
            return sha
    return ""


def _read_regular_file_no_symlinks(root: Path, rel_path: str) -> str | None:
    """Read a regular file under root without following symlinks in any path component."""
    root_resolved = root.resolve()
    current = root_resolved
    parts = Path(rel_path).parts
    for part in parts:
        current = current / part
        if current.is_symlink():
            raise AssertionError(f"Symlink disallowed in working-tree baseline path: {rel_path}")
        if not current.exists():
            return None
    resolved = current.resolve()
    if not resolved.is_relative_to(root_resolved) or not resolved.is_file():
        raise AssertionError(f"Unsafe baseline file path: {rel_path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(current, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise AssertionError(f"Non-regular file disallowed in baseline path: {rel_path}")
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            return fh.read()
    finally:
        if fd >= 0:
            os.close(fd)


def load_base_files(repo_root: Path, base_sha: str | None = None) -> dict[str, str]:
    """Load strictly the app-only baseline files (never benchmark or answer files)."""
    if base_sha:
        tree_listing = _git(repo_root, "ls-tree", "-r", "--name-only", base_sha)
        if tree_listing is None:
            raise ValueError(f"Unable to inspect baseline commit tree: {base_sha}")
        for entry in tree_listing.splitlines():
            if entry and entry not in APP_ONLY_FILES:
                raise AssertionError(
                    f"Non-app file present in baseline commit {base_sha}: {entry}"
                )

    files: dict[str, str] = {}
    for rel in APP_ONLY_FILES:
        if base_sha:
            content = _git(repo_root, "show", f"{base_sha}:{rel}", strip=False)
            if content is not None:
                files[rel] = content
                continue
        # Fallback to working tree app files (never benchmark README.md; use docs/report-service.md)
        src_rel = "docs/report-service.md" if rel == "README.md" else rel
        content = _read_regular_file_no_symlinks(repo_root, src_rel)
        if content is not None:
            files[rel] = content
    return files


def load_cases(repo_root: Path, cases_dir: Path | None = None) -> list[CaseSpec]:
    """Load all case directories sorted by ID with pinned Git SHAs when available."""
    root = repo_root.resolve()
    cdir = cases_dir or (root / "cases")
    base_sha = resolve_ref_sha(root, "pilot/base", "upstream/pilot/base", "origin/pilot/base")

    specs: list[CaseSpec] = []
    for entry in sorted(cdir.iterdir()):
        if not entry.is_dir() or not entry.name.isdigit():
            continue
        case_id = entry.name.zfill(2)
        title = (entry / "title.txt").read_text(encoding="utf-8").strip()
        body = (entry / "body.md").read_text(encoding="utf-8").strip()
        patch = (entry / "change.patch").read_text(encoding="utf-8")
        evidence_path = entry / "evidence.md"
        evidence = evidence_path.read_text(encoding="utf-8").strip() if evidence_path.exists() else None
        branch_name = f"pilot/{case_id}"
        head_sha = resolve_ref_sha(
            root,
            branch_name,
            f"upstream/{branch_name}",
            f"origin/{branch_name}",
        )
        specs.append(
            CaseSpec(
                case_id=case_id,
                title=title,
                body=body,
                patch=patch,
                evidence=evidence,
                base_sha=base_sha,
                head_sha=head_sha,
                branch_name=branch_name,
            )
        )
    return specs


def build_isolated_input(
    case: CaseSpec,
    context_mode: ContextMode,
    repo_root: Path | None = None,
) -> IsolatedReviewInput:
    """Construct an isolated review payload that excludes all benchmark notes & answer keys."""
    if context_mode == ContextMode.WITH_SNAPSHOT and not case.has_snapshot:
        raise ValueError(f"Case {case.case_id} has no deployment snapshot for with_snapshot mode.")

    body = case.body
    if context_mode == ContextMode.WITH_SNAPSHOT and case.evidence:
        body = f"{case.body}\n\n## Deployment Snapshot\n\n{case.evidence}"

    base_files = load_base_files(repo_root, case.base_sha or None) if repo_root else {}

    payload = IsolatedReviewInput(
        case_id=case.case_id,
        title=case.title,
        body=body,
        diff=case.patch,
        base_sha=case.base_sha or "pilot/base",
        head_sha=case.head_sha or f"case-{case.case_id}",
        context_mode=context_mode,
        base_files=base_files,
    )
    assert_no_leakage(payload)
    return payload


def find_forbidden_marker(text: str) -> str | None:
    """Return the first forbidden benchmark marker found in text, or None."""
    low = text.lower()
    for marker in FORBIDDEN_PROMPT_MARKERS:
        if marker.lower() in low:
            return marker
    return None


def assert_no_leakage(payload: IsolatedReviewInput) -> None:
    """Guardrail verifying no benchmark rubric or hidden file leaked into reviewer input."""
    for filename in payload.base_files:
        if filename not in APP_ONLY_FILES:
            raise AssertionError(f"Non-app file leaked into base_files: {filename}")

    for line in payload.diff.splitlines():
        if line.startswith(
            (
                "new file mode 120000",
                "deleted file mode 120000",
                "old mode 120000",
                "new mode 120000",
            )
        ) or (line.startswith("index ") and " 120000" in line):
            raise AssertionError("Symlink entries are forbidden in isolated case patches.")
        if line == "GIT binary patch":
            raise AssertionError("Binary patches are forbidden in isolated case patches.")

    for diff_path in extract_patch_paths(payload.diff):
        if not is_allowed_app_path(diff_path):
            raise AssertionError(f"Non-app file referenced in patch: {diff_path}")

    fields = [
        payload.title,
        payload.body,
        payload.diff,
        payload.base_sha,
        payload.head_sha,
        *payload.base_files.values(),
    ]
    marker = find_forbidden_marker("\n".join(fields))
    if marker is not None:
        raise AssertionError(f"Forbidden benchmark marker leaked into prompt: {marker}")
