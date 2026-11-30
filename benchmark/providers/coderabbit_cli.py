"""CodeRabbit CLI adapter (runs when `coderabbit` CLI and auth/API key are available)."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile

from benchmark.models import (
    AttemptStatus,
    ExtractedFinding,
    IsolatedReviewInput,
    ReviewAttempt,
    utc_now_iso,
)
from benchmark.providers.base import (
    AttemptContext,
    ProviderReadiness,
    ReviewerProvider,
    build_base_attempt,
)


class CodeRabbitCLIProvider(ReviewerProvider):
    """Executes `coderabbit review --plain` on an isolated temporary repository."""

    name = "coderabbit_cli"
    integration_type = "cli"

    def __init__(self, binary: str | None = None) -> None:
        self.binary = binary or shutil.which("coderabbit") or ""

    def check_readiness(self) -> ProviderReadiness:
        if not self.binary:
            return ProviderReadiness(
                provider=self.name,
                ready=False,
                integration_type=self.integration_type,
                summary="CodeRabbit CLI binary not found on PATH.",
                setup_steps=[
                    "Install CodeRabbit CLI: curl -fsSL https://cli.coderabbit.ai/install.sh | sh",
                    "Authenticate with `coderabbit auth login` or export CODERABBIT_API_KEY.",
                ],
                detected_model_or_plan="coderabbit-cli",
            )
        return ProviderReadiness(
            provider=self.name,
            ready=True,
            integration_type=self.integration_type,
            summary=f"CodeRabbit CLI found at {self.binary}.",
            setup_steps=[],
            detected_model_or_plan="coderabbit-cli",
        )

    def run_review(self, review_input: IsolatedReviewInput, ctx: AttemptContext) -> ReviewAttempt:
        readiness = self.check_readiness()
        attempt = build_base_attempt(
            provider=self.name,
            review_input=review_input,
            ctx=ctx,
            trigger=self.integration_type,
            pr_ref=f"cli:case-{review_input.case_id}",
            model_or_plan=readiness.detected_model_or_plan,
        )
        if not readiness.ready:
            attempt.status = AttemptStatus.PENDING_MANUAL_SETUP
            attempt.error = "; ".join(readiness.setup_steps)
            attempt.completed_at = utc_now_iso()
            return attempt

        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            for rel, body in review_input.base_files.items():
                dest = work / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(body, encoding="utf-8")
            subprocess.run(["git", "init", "-q"], cwd=work, check=True)
            subprocess.run(["git", "config", "user.email", "bench@example.invalid"], cwd=work, check=True)
            subprocess.run(["git", "config", "user.name", "Bench"], cwd=work, check=True)
            subprocess.run(["git", "add", "."], cwd=work, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=work, check=True)
            patch_file = work / ".bench.patch"
            patch_file.write_text(review_input.diff, encoding="utf-8")
            subprocess.run(["git", "apply", "-p0", str(patch_file)], cwd=work, check=True)
            patch_file.unlink()
            subprocess.run(["git", "add", "."], cwd=work, check=True)

            proc = subprocess.run(
                [self.binary, "review", "--plain", "--type", "uncommitted"],
                cwd=work,
                capture_output=True,
                text=True,
                timeout=ctx.timeout_seconds,
                env=os.environ.copy(),
            )
            attempt.raw_response = {"returncode": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}
            combined = f"{proc.stdout}\n{proc.stderr}".lower()
            if proc.returncode != 0:
                if "login" in combined or "auth" in combined:
                    attempt.status = AttemptStatus.PENDING_MANUAL_SETUP
                elif "quota" in combined or "limit" in combined or "trial" in combined:
                    attempt.status = AttemptStatus.QUOTA_STOPPED
                else:
                    attempt.status = AttemptStatus.FAILED
                attempt.error = (proc.stderr or proc.stdout).strip()[:500]
                attempt.completed_at = utc_now_iso()
                return attempt

            text = proc.stdout.strip()
            findings: list[ExtractedFinding] = []
            if text and "no issues found" not in text.lower():
                findings.append(
                    ExtractedFinding(
                        finding_id="cr-cli-1",
                        file_path=None,
                        line=None,
                        severity="comment",
                        summary=text.splitlines()[0][:180],
                        raw_text=text,
                    )
                )
            attempt.findings = findings
            attempt.status = AttemptStatus.COMPLETED
            attempt.completed_at = utc_now_iso()
            return attempt
