"""Official Proofline CLI integration adapter (runs when `proofline` CLI is installed & authenticated)."""

from __future__ import annotations

import json
import os
import shlex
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
    normalize_line_number,
    redact_secrets,
    run_cli_in_isolated_repo,
)

PROOFLINE_ALLOWED_ENV_VARS: tuple[str, ...] = (
    "PROOFLINE_API_KEY",
    "PROOFLINE_TOKEN",
    "PROOFLINE_ORG",
    "PROOFLINE_HOST",
    "PROOFLINE_API_URL",
)


class ProoflineCLIProvider(ReviewerProvider):
    """Runs `proofline` CLI locally against an isolated git diff/repo checkout."""

    name = "proofline_cli"
    integration_type = "cli"

    def __init__(self, binary: str | None = None) -> None:
        self.binary = binary or shutil.which("proofline") or ""

    def check_readiness(self) -> ProviderReadiness:
        if not self.binary:
            return ProviderReadiness(
                provider=self.name,
                ready=False,
                integration_type=self.integration_type,
                summary="Proofline CLI binary not found on PATH.",
                setup_steps=[
                    "Install Proofline CLI: curl -fsSL https://proofline.sh/cli | sh",
                    "Authenticate & connect org: proofline login && proofline setup",
                ],
                detected_model_or_plan="proofline-cli",
            )
        return ProviderReadiness(
            provider=self.name,
            ready=True,
            integration_type=self.integration_type,
            summary=f"Proofline CLI found at {self.binary}.",
            setup_steps=[],
            detected_model_or_plan="proofline-cli",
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

        cmd = [self.binary, "review", "--json"]
        raw_cli_args = os.environ.get("PROOFLINE_CLI_ARGS")
        if raw_cli_args:
            try:
                cmd.extend(shlex.split(raw_cli_args))
            except ValueError as exc:
                attempt.status = AttemptStatus.FAILED
                attempt.error = f"Invalid PROOFLINE_CLI_ARGS configuration: {exc}"
                attempt.completed_at = utc_now_iso()
                return attempt

        proc = run_cli_in_isolated_repo(
            provider_name=self.name,
            review_input=review_input,
            ctx=ctx,
            cmd=cmd,
            attempt=attempt,
            allowed_env_vars=PROOFLINE_ALLOWED_ENV_VARS,
            stage_patch=False,
        )
        if proc is None:
            return attempt

        secrets = [os.environ[k] for k in PROOFLINE_ALLOWED_ENV_VARS if k in os.environ]
        attempt.raw_response = {"returncode": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}
        combined = f"{proc.stdout}\n{proc.stderr}".lower()
        if proc.returncode != 0:
            if "login" in combined or "auth" in combined or "unauthorized" in combined:
                attempt.status = AttemptStatus.PENDING_MANUAL_SETUP
            elif "quota" in combined or "credit" in combined or "limit" in combined:
                attempt.status = AttemptStatus.QUOTA_STOPPED
            else:
                attempt.status = AttemptStatus.FAILED
            attempt.error = redact_secrets((proc.stderr or proc.stdout).strip(), secrets)[:500]
            attempt.completed_at = utc_now_iso()
            return attempt

        findings: list[ExtractedFinding] = []
        try:
            parsed = json.loads(proc.stdout)
        except json.JSONDecodeError:
            if proc.stdout.strip():
                findings.append(
                    ExtractedFinding(
                        finding_id="pl-cli-1",
                        file_path=None,
                        line=None,
                        severity="comment",
                        summary=proc.stdout.strip().splitlines()[0][:180],
                        raw_text=proc.stdout.strip(),
                    )
                )
        else:
            if not isinstance(parsed, dict):
                attempt.status = AttemptStatus.FAILED
                attempt.error = (
                    f"Invalid JSON response from proofline CLI: expected object, got {type(parsed).__name__}"
                )
                attempt.completed_at = utc_now_iso()
                return attempt
            raw_findings = parsed.get("findings", [])
            if not isinstance(raw_findings, list):
                attempt.status = AttemptStatus.FAILED
                attempt.error = "Invalid JSON response from proofline CLI: 'findings' must be a list"
                attempt.completed_at = utc_now_iso()
                return attempt
            for idx, item in enumerate(raw_findings, start=1):
                if not isinstance(item, dict):
                    attempt.status = AttemptStatus.FAILED
                    attempt.error = (
                        f"Invalid JSON response from proofline CLI: finding #{idx} must be an object"
                    )
                    attempt.completed_at = utc_now_iso()
                    return attempt
                findings.append(
                    ExtractedFinding(
                        finding_id=f"pl-cli-{idx}",
                        file_path=item.get("file") or item.get("file_path"),
                        line=normalize_line_number(item.get("line")),
                        severity=str(item.get("severity", "comment")),
                        summary=str(item.get("summary") or item.get("message") or "")[:180],
                        raw_text=json.dumps(item, ensure_ascii=True),
                    )
                )

        attempt.findings = findings
        attempt.status = AttemptStatus.COMPLETED
        attempt.completed_at = utc_now_iso()
        return attempt
