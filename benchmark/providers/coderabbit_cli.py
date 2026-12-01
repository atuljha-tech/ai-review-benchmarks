"""CodeRabbit CLI adapter (runs when `coderabbit` CLI and auth/API key are available)."""

from __future__ import annotations

import os
import shutil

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
    redact_secrets,
    run_cli_in_isolated_repo,
)

CODERABBIT_ALLOWED_ENV_VARS: tuple[str, ...] = ("CODERABBIT_API_KEY",)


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

        proc = run_cli_in_isolated_repo(
            provider_name=self.name,
            review_input=review_input,
            ctx=ctx,
            cmd=[self.binary, "review", "--plain", "--type", "uncommitted"],
            attempt=attempt,
            allowed_env_vars=CODERABBIT_ALLOWED_ENV_VARS,
            stage_patch=True,
        )
        if proc is None:
            return attempt

        secrets = [os.environ[k] for k in CODERABBIT_ALLOWED_ENV_VARS if k in os.environ]
        attempt.raw_response = {"returncode": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}
        combined = f"{proc.stdout}\n{proc.stderr}".lower()
        if proc.returncode != 0:
            if "login" in combined or "auth" in combined:
                attempt.status = AttemptStatus.PENDING_MANUAL_SETUP
            elif "quota" in combined or "limit" in combined or "trial" in combined:
                attempt.status = AttemptStatus.QUOTA_STOPPED
            else:
                attempt.status = AttemptStatus.FAILED
            attempt.error = redact_secrets((proc.stderr or proc.stdout).strip(), secrets)[:500]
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
