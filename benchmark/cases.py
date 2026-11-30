"""Case catalog loading, Git commit pinning, and zero-leakage payload assembly."""

from __future__ import annotations

from pathlib import Path
import subprocess

from benchmark.models import CaseSpec, ContextMode, IsolatedReviewInput


APP_ONLY_FILES = (
    "README.md",
    "console.py",
    "migrations/001_initial.sql",
    "reports.py",
)

FORBIDDEN_PROMPT_MARKERS = (
    "TRUE_POSITIVE",
    "FALSE_POSITIVE",
    "answer key",
    "docs/protocol.md",
    "expected_defect",
    "grading",
)


def _git(repo_root: Path, *args: str) -> str | None:
    try:
        out = subprocess.check_output(
            ["git", "-C", str(repo_root), *args],
            stderr=subprocess.DEVNULL,
            text=True,
        )
        return out.strip()
    except (subprocess.CalledProcessError, OSError):
        return None


def resolve_ref_sha(repo_root: Path, *candidates: str) -> str:
    for ref in candidates:
        sha = _git(repo_root, "rev-parse", "--verify", f"{ref}^{{commit}}")
        if sha:
            return sha
    return ""


def load_base_files(repo_root: Path, base_sha: str | None = None) -> dict[str, str]:
    """Load strictly the app-only baseline files (never benchmark or answer files)."""
    files: dict[str, str] = {}
    for rel in APP_ONLY_FILES:
        if base_sha:
            content = _git(repo_root, "show", f"{base_sha}:{rel}")
            if content is not None:
                files[rel] = content
                continue
        # Fallback to working tree app files (reading README from docs/report-service.md if needed)
        if rel == "README.md" and (repo_root / "docs" / "report-service.md").exists():
            files[rel] = (repo_root / "docs" / "report-service.md").read_text(encoding="utf-8")
        elif (repo_root / rel).exists():
            files[rel] = (repo_root / rel).read_text(encoding="utf-8")
    return files


def load_cases(repo_root: Path, cases_dir: Path | None = None) -> list[CaseSpec]:
    """Load all case directories sorted by ID with pinned Git SHAs when available."""
    root = repo_root.resolve()
    cdir = cases_dir or (root / "cases")
    base_sha = resolve_ref_sha(root, "pilot/base", "upstream/pilot/base", "origin/pilot/base", "HEAD")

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


def assert_no_leakage(payload: IsolatedReviewInput) -> None:
    """Guardrail verifying no benchmark rubric or hidden file leaked into reviewer input."""
    for filename in payload.base_files:
        if filename not in APP_ONLY_FILES:
            raise AssertionError(f"Non-app file leaked into base_files: {filename}")
    combined = "\n".join([payload.title, payload.body, payload.diff]).lower()
    for marker in FORBIDDEN_PROMPT_MARKERS:
        if marker.lower() in combined:
            raise AssertionError(f"Forbidden benchmark marker leaked into prompt: {marker}")
